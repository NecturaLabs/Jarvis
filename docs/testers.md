# Testers: Jarvis on someone else's computer

A tester runs the cross-platform `jarvis` client on their own computer (Linux, Windows or macOS). The agent, its tools
and its questions run there. The gateway on your PC receives model requests, including file contents and
command output the agent puts in the conversation, plus [Jarvis guidance](reference/chat.md#jarvis-instructions).
The host handles web searches and page reads. It also handles sign-in, usage and remote workspace
requests. Voice features send microphone audio and reply text for processing. Spotify actions use the signed-in account’s grant. The gateway forwards model calls to Strata and keeps your key on your PC. [ADR 0061](adr/0061-testers-run-jarvis-on-their-own-computer.md) records why.

Chat deadlines include time asleep on Linux. On Windows and macOS, chat uses the system monotonic
clock, which may pause during sleep.

## What you do once

1. Follow [web-chat.md](web-chat.md) to serve the web chat over HTTPS. Grant your account owner access
   with `--owner` on the allowlist command.
2. Run `jarvisctl webchat allow --state-dir … <id>` for a tester's Discord ID.
   For Google, pass the email address in place of the ID.
   They must sign in to the web chat once and accept the terms.
3. Optionally give them a tier (T1 is the default): `jarvisctl webchat tier --state-dir … T2 <id>`, or
   use the Accounts page.
4. Set the repository variable `TESTER_SERVER_URL` to the web chat's address before a tester release, so
   `jarvis login` needs no `--server`. Without it, save the address with `jarvis server URL` before login.

## What the tester does

On the signed-in home page, select **Install CLI & ACP** below the starter prompts.
The terminal and an editor use the same installation. For the development build, install
[uv](https://docs.astral.sh/uv/getting-started/installation/) and run

~~~sh
uv tool install --python 3.14 "jarvis @ https://github.com/NecturaLabs/Jarvis/archive/refs/heads/dev.zip#subdirectory=packages/jarvis"
~~~

After a tester release is published, its installers include uv and the release build.

- Linux and macOS: `curl -LsSf https://github.com/NecturaLabs/Jarvis/releases/latest/download/install-tester.sh | sh`
- Windows (PowerShell): `irm https://github.com/NecturaLabs/Jarvis/releases/latest/download/install-tester.ps1 | iex`

Sign in to the gateway with the command from the home page, then start the terminal.

```
jarvis login              # or: jarvis login --server https://your-backend.example
jarvis                    # opens the chat
```

`jarvis login` prints an eight-letter code and a link. The tester opens the link in a browser signed in to the
web chat, checks that the code matches and presses Allow.

The client stores its config and sessions under `jarvis/`. The host uses `jarvis-host/`.
Run `jarvis server` to see the selected endpoint, `jarvis server URL` to set it or
`jarvis server --reset` to restore the release default. Login asks for a URL only when
no address is available. Changing the setting leaves the active sign-in on its original server.
To switch, log out, set the address and log in again.

Run `jarvis logout` before uninstalling to revoke the computer's sign-in on the server.

## What a tester can do

| Command | What it does |
|---|---|
| `jarvis` | [Inline terminal chat](reference/chat.md). Use `/rename` to change the automatic session name. |
| `jarvis -r [ID]` / `jarvis -c` | Choose a conversation from this folder or continue its most recent one. |
| `jarvis -p "…"` | one request, answer printed |
| `jarvis login` / `jarvis logout` | sign this computer in, or out (logout revokes it on the server) |
| `jarvis trust` | list trusted folders; `--remove <folder>` forgets one |
| `jarvis usage` | tier, five-hour and weekly use, and when each resets |
| `jarvis status` / `jarvis doctor` | inspect sign-in, model connectivity and cached voice support |
| `jarvis model` / `jarvis tools` | inspect the served model or list tools |
| `jarvis archive PATH.zip` | export local session files, history and the audit log |
| `jarvis forget --everything` | clear those files while keeping the sign-in |
| `jarvis update` / `jarvis uninstall` | print installation or removal instructions |
| `jarvis uninstall --yes` | Clear the local sign-in. Add `--purge-state` to also delete saved sessions and cached voice detection data. |

In an ACP editor add a local stdio agent with command `jarvis` and argument `acp`.
The editor starts `jarvis acp` and can cancel a running prompt. It receives the action
and target for each tool call. Open `jarvis` in the project first to trust it. By default
an editor session in an untrusted folder can chat but has no local file or shell tools.
Use `jarvis spotify login` to connect Spotify through the
same account as Jarvis Web. `jarvis spotify status` checks the grant and `jarvis spotify logout`
disconnects it for both clients. Spotify credentials stay on the server.

Press Ctrl+G to start dictating and again to insert the transcript. With `/wake on` enabled, the client sends speech bursts to the host
for wake detection, even before a match. Stop with `/wake off`. Use `--no-voice` for a text-only session.
PC audio and desktop controls stay on the host.

The trust list and audit log mask token-shaped secrets and credentials such as `token=…` in folder
names. The approval prompt shows the exact folder so you can check what you are authorizing.

The first time Jarvis works in a folder it asks whether to trust it; no means it exits. After that, before
each command it asks: `y` runs it, `a` runs it and every command for the rest of the session, `n` refuses it.
Every file it writes is shown with its path and size. `jarvis --yolo` skips the folder question and every
command question, prints a warning and logs each command. Every model call, answer and refusal is kept in the
tester's local log. A command stops after 180 seconds unless `[coding.shell]` says otherwise.

## Usage limits

| Tier | Five hours | Week |
|---|---|---|
| T0 | no limit | no limit |
| T1 (default) | 1,000,000 tokens | 12,000,000 tokens |
| T2 | 5,000,000 | 60,000,000 |
| T3 | no limit | 120,000,000 |

Tokens are those Strata reports, in and out. Cached prompt tokens count at a tenth once Strata reports them.
The five-hour window starts at an account's first call and ends five hours later; the week resets at a fixed
time set by the account's first use. The web chat and the CLI share an account's limits. At 80 % the CLI and
the web chat warn; over a limit the call is refused with the reset time. Your account is T0. The values are in
the web chat's config (`[testers]`, see [configuration.md](configuration.md#testers-tester-accounts-and-their-limits)).

The tester sees their use under **Profile settings > Usage** in the web chat. You see every account in
**Whitelist & users > Accounts**, where you can change a tier, reset or pause an account, or sign out its
computers; the server's `--usage` flag prints the same list and Strata's cache hit rate. When several
testers use Jarvis at once, raise `strata.conversation_cache_slots` so each conversation keeps its cache.

Each non-T0 account also has hourly workspace transfer limits (configurable under `[testers]`): 2 GB per hour
for uploads plus what Jarvis writes into the workspace, and 10 GB per hour for downloads. T0 has no transfer
limit. Both appear as bars beside token usage. A signed-in computer can also list, read, create, update,
rename and delete files in its own workspace through `/gateway/v1/workspace/`; the server always binds each
call to the signed-in account's own workspace and enforces the same transfer limits. Web chat and CLI
conversations stay separate: only the account, sign-in, limits and workspace files are shared.
Workspace ZIPs omit entries with backslashes or colons in their names because Windows treats them as
path separators, drive names or alternate data streams.

In **Whitelist & users > Accounts**, the owner can reset one account or everyone, for all four
counters or one window. See [usage resets and server commands](web-chat.md#usage-and-the-owners-accounts-list).

## Workspace artifacts and sharing

Jarvis provides four typed chat tools (`artifact_create`, `artifact_update`, `artifact_list`, `artifact_delete`)
that save research, plans, code, HTML and notes sorted under `artifacts/<category>/` in the user's workspace.
Jarvis checks artifact titles and paths against outside text before writing. The model can use a path
from the artifact list, but a page cannot choose a document to replace. The list shows only filenames
the artifact tools accept.
In chat, Jarvis writes research and plans as artifacts by default. Every account can preview markdown, sandboxed
HTML (`sandbox=""` iframe) and code artifacts, edit them inline, and manage sharing under the **Artifacts** tab
in Jarvis web:

- **Private** (default): only the owner can view or edit the artifact.
- **Public link** (`/a/<id>`): anyone with the link can view it read-only without signing in.
- **Specific people (whitelist)**: the owner adds Google email addresses or Discord user IDs per artifact.
  Visitors sign in through an isolated view-only flow (`/artifact-auth/{google,discord}/start`) that sets a
  separate `jarvis-viewer` cookie and never grants Jarvis web chat approval or access. Shared views count against
  the artifact owner's hourly download limit.

A link works only for the content you shared. After an edit or replacement, share the new version
from the Artifacts tab if you want people to see it.

## Taking access away

- One computer: the tester's Devices list in the web chat, your Accounts page, or the tester's `jarvis logout`.
- An account: `--revoke` as for the web chat. All its computers stop at once.
- Everyone: a new version of the terms pauses every computer until its owner accepts.
