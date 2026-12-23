# Testers: Jarvis on someone else's computer

A tester runs the cross-platform `jarvis` client on their own computer (Linux, Windows or macOS). The agent, its tools
and its questions run there. The gateway on your PC receives model requests, including file contents and
command output the agent puts in the conversation, plus [Jarvis guidance](reference/chat.md#jarvis-instructions).
The host searches the web and Reddit, reads pages and retrieves archived Reddit comments.
It also handles sign-in, usage and remote workspace
requests. Voice features send microphone audio and reply text for processing. Spotify actions use the signed-in account’s grant. The gateway forwards model calls to Strata and keeps your key on your PC. [ADR 0061](adr/0061-testers-run-jarvis-on-their-own-computer.md) records why.

The terminal and `jarvis -p` have no overall time, step or tool-call limit.
Esc cancels the current request. On your next turn Jarvis checks the interrupted
work, cleans up its own partial changes as needed and follows your latest direction.

## What you do once

1. Follow [web-chat.md](web-chat.md) to serve the web chat over HTTPS. Grant your account owner access
   with `--owner` on the allowlist command.
2. Run `jarvisctl webchat allow --state-dir … <id>` for a tester's Discord ID.
   For Google, pass the email address in place of the ID.
   They must sign in to the web chat once and accept the terms.
3. Optionally give them a tier (T1 is the default): `jarvisctl webchat tier --state-dir … T2 <id>`, or
   open **Usage** in the sidebar as an owner.
4. While you work on Jarvis, `jarvisctl webchat maintenance --state-dir … on` turns testers away in words, in the
   page and in the terminal client. `off` lets them in again ([more](web-chat.md)).
5. [Build the site](playbook/testers.md#publish-a-cli-build) with the public page and gateway origins.

## What the tester does

On a desktop, open **CLI & ACP** in Jarvis Web. Choose your system and run the
command in a terminal. It verifies the native client for Linux, macOS or Windows
on x64 or ARM64 and sets the gateway if you haven’t chosen one.

Open a new terminal and run `jarvis` in your project folder. On first use, open
the link, check that the browser shows the code from the terminal and select
**Allow**. If you’re already signed in, Jarvis opens your chat directly.
For an editor, sign in from the terminal first, then use `jarvis` with the argument `acp`.

If your shell can’t find `jarvis`, add the directory printed by the installer to
PATH and restart your terminal and editor. You can also use the full executable
path in your editor. If another installation owns the same file, move it or
uninstall it with its original package manager before installing this build.

`jarvis --version` shows `b` followed by the commit count at publication.
Run `jarvis update` to check for a newer Web build and install it. Open a new
session to use the update. Your settings, sign-in and conversations stay in place.
If an older build tells you to reinstall, close Jarvis and rerun the install
command from **CLI & ACP**.
On Windows, if an interruption during replacement leaves the command
unavailable, rerun that installer. It checks the previous executable against
the installation receipt before restoring it.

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
| `jarvis update` | Check for and install a newer client build. |
| `jarvis uninstall` | Print removal instructions. |
| `jarvis uninstall --yes` | Remove the installed client. Your chats, settings and sign-in stay, and it says where they are. |

Use [`jarvis acp`](#editor-sessions) in your editor’s local stdio agent settings.
Use `jarvis spotify login` to connect Spotify through the
same account as Jarvis Web. `jarvis spotify status` checks the grant and `jarvis spotify logout`
disconnects it for both clients. Spotify credentials stay on the server.

Press Ctrl+G to start dictating and again to insert the transcript. With `/wake on` enabled, the client sends speech bursts to the host
for wake detection, even before a match. Stop with `/wake off`. Use `--no-voice` for a text-only session.
Desktop controls stay on the host.

The trust list and audit log mask token-shaped secrets and credentials such as `token=…` in folder
names. The approval prompt shows the exact folder so you can check what you are authorizing.

## Letting the people in a call talk to Jarvis

On Linux with PipeWire, `jarvis --pc-audio` lets the people in a call ask Jarvis instead of you. It is off until you set
`enabled = true` and the apps to hear, such as `apps = ["discord"]`, under `[pc_audio]` in the client's `config.toml`.

- **Tell the people in the call first.** While it runs, what they say goes to the gateway you are signed in to, which looks
  for the wake word and writes down the requests. Speech without it is dropped there.
- They can chat, look things up and control what your Spotify plays. They cannot reach your files, run commands or
  change your playlists. The requests count against your own limits.
- Share your whole screen with its sound, so that they hear the answers. They hear everything your computer plays.

[The client's README](../cli-rs/README.md#let-the-people-in-a-call-talk-to-jarvis) has the details.

## Local permissions

Jarvis asks whether to trust the starting folder. You can name another local file
or directory by absolute path, including on a different Windows drive. In Ask,
Auto-accept edits, Plan and Read-only, allow access once or allow the displayed folder
for this session. Changing modes, clearing the chat or resuming another session
clears that permission. It never grants shell approval.

Shift+Tab cycles through the first five modes. Start Read-only with `--read-only`.

| Mode | What happens on this PC |
| --- | --- |
| Ask | Review edits and most commands. Simple reads can run without a prompt. |
| Auto-accept edits | Apply local edits and simple filesystem commands in scope. Other commands still ask. |
| Plan | Research and propose a plan. Switch modes before running commands or making changes. |
| YOLO (`--yolo`) | Skip folder, local edit and command prompts. Keep duplicate and source checks. |
| YOLOFR (`--yolofr`) | Skip local prompts and allow repeated local file operations and commands, even when their targets came from outside content. |
| Read-only | Inspect files without editing them, running commands or changing services. |

Local files and command output can suggest commands and files to edit. The selected mode decides
whether to ask. At a command prompt, choose `y` for one command, `a` for all commands this
session or `n` to decline. A program or file can suggest harmful commands.
YOLOFR can also act on text from websites. Use a disposable environment when
working with content you don’t trust. Commands run with your OS permissions.
YOLOFR gives no additional rights on the gateway, in an editor or in remote storage.

A command stops after 180 seconds
unless `[coding.shell]` says otherwise. Jarvis hears that it ran out of time and carries on.
On Linux and macOS a command returns when it is over, even if it started a server with `&`.
The server keeps running until the chat closes. On Windows, a command waits for what it started.
Esc stops waiting for a gateway tool and asks Windows to
stop the running command and its children. Check for changes before retrying. A remote action
may already have run, and a process that detached from its shell may still be running.

## Reading CLI results

`jarvis --agent -p` reports how the request ended in `outcome`. Each model call
uses `coding.request_timeout_s` (600 seconds by default). The shell has its own timeout.

Each entry in `tool_outcomes` identifies an attempt by ID and operation. Inspect
`started`, `outcome`, `source` and `reason` to distinguish a refused operation
from a process that ran and failed. The receipts omit arguments and output. For commands that ran, `mode` identifies a
shell or direct check, `changes` counts observed paths and `incomplete` flags gaps in the inventory.
A verified `exit` in `checks` confirms only the direct process exit code. Check
that the intended tests ran and covered the change.

The terminal client and `jarvis acp` send model steps over one authenticated WebSocket
per active session. Long idle periods, sign-in changes, and dropped connections can
require a new socket. Older gateways without the WebSocket route still work over HTTP.
Local tools and ACP messages between the editor and CLI are unchanged.

The interactive terminal shows **Requesting model output** when a model step starts, including
after a tool runs. This does not mean the previous step failed. **Retrying Jarvis request** means
a connection attempt failed or the gateway confirmed the model call never started. Jarvis retries
at most twice within the request deadline. It does not retry a broken reply stream, a request with
unknown delivery or a rate limit.

Between requests, use `/compact` to summarize earlier turns in the same session.
Jarvis keeps the latest exchange intact unless it is long, and saves the summary for `/resume`.
Wait for the current request to finish. Jarvis skips small exchanges and
declines another compaction on the same history. A failed, incomplete or
longer summary leaves your conversation unchanged.
Use `/context` to see the current token estimate.

The footer keeps `CTX` visible during a turn once context usage is available.
While a command runs, the live line shows the current step and elapsed time.
It distinguishes scanning, running and checking changes. After ten seconds
without new progress the line shows how long it has been quiet. Jarvis checks the 400 ms scan limit between
directory entries. If it stops early, it marks the inventory incomplete.

Each call shows what it was given and a short result: the command and the start of
its output, the lines a write added, or the changed lines of an edit. A long command shows
its first two lines, and paths in the project start from its folder. Press Ctrl+O
or click a call to see all of it. What Jarvis writes between calls appears
too. While it works, its task list sits under the progress line. An unfinished list
stays above the message box until it is finished, replaced or you leave the chat, and returns
when you resume it. The token count covers the whole request.

Jarvis names a chat by its topic and renames it when you start something different.
A name you set with `/rename` stays.

You can write to Jarvis while it works. It answers a question in a sentence or two
and carries on.

On Windows the footer shows CPU and RAM usage. When Windows identifies
the GPU with the most dedicated memory, Jarvis shows its busiest engine.
Dedicated memory appears when Windows supplies matching usage and capacity. Under WSL the footer labels
the Linux guest's readings **WSL**. They can differ from Windows Task Manager.

On Windows, `Exit 0` means the shell returned zero. Check the file or other
expected result before relying on it. A blocked action never started.
A skipped call can be a duplicate or a shell submitted as a direct check.

Join direct checks with `&&` to run them in order under one approval. The
first failed step stops the sequence. Shell pipelines provide a shell exit
status only. In YOLO or an already-approved session, a terminal Shell call
with possible sudo password input can run. Jarvis hides the command in
receipts and hides its output. It does not ask you to approve a hidden
command. Direct checks, editor calls and `!` commands still refuse sudo
password input. Keep passwords out of commands and chat.
A shell interpreter submitted as a direct check returns `shell_check` before
anything starts. The request counts as failed. If tasks remain open, Jarvis can
inspect files and report what it could not verify. Otherwise the request ends.
Jarvis cannot retry the command during this request.

The session keeps a record of each action. A pending action has no final receipt. An
uncertain action may have run. These records allow retries. Jarvis checks what changed
first to avoid doing work twice. `/compact` does not clear
these records. For `already_recorded`, check the existing
result. The CLI makes room for new actions by compacting older receipts automatically.
It retains unresolved actions, protection against repeated work and the latest
available undo per file. If those records alone fill the storage budget,
`recovery_full` stops new actions. For
`recovery_unavailable`, check project access and local storage. A
`receipt_failed` command started but Jarvis could not record the result.
Inspect changes before repeating any work.

For multi-step work, the CLI gives Jarvis a task list. If Jarvis answers with a status update while tasks are open,
the CLI prompts it to continue once. If Jarvis answers again without using a tool,
the CLI shows that answer. After another tool call, the CLI can prompt Jarvis
again. A new successful tool call, apart from a plan update, resets the
five-reminder limit. Reminders grant no extra access and do not retry
blocked commands. When Jarvis changes files or runs commands three times without
updating its list, the CLI shows it the list again.

Before a final answer appears, the CLI compares its claims with what ran. A
passing test run, build or browser check supports saying so until a file changes.
Jarvis gets two chances to correct an answer. After that you see its own words with a note
on what could not be confirmed.

A path taken from command output can trigger `outside_target` even with
`--yolo`. Jarvis can discover files with the project listing and search tools,
read a complete file and propose an exact edit. A stale read can be refreshed.
A denied edit blocks commands, including checks, for the rest of the request
(`edit_denied`). Read-only inspection remains available.

## Remote files

When asking Jarvis to work on remote files, name the remote workspace or document.
A local refusal never grants permission to write remotely. The CLI creates new
files without overwriting. For changes and deletions it first reads the complete
remote file. A conflict requires another read. The server advertises conditional
deletion in the file response. The new `delete-if-current` route requires a revision
and accepts one regular file. A client connected to a server without this capability
leaves the file in place.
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

The tester sees their use under **Settings → Usage** in the web chat. You see every account in
**Usage**, where you can change a tier, or reset or pause an account; the server's `--usage` flag prints the same list and Strata's cache hit rate. When several
testers use Jarvis at once, raise `strata.conversation_cache_slots` so each conversation keeps its cache.

Each non-T0 account also has hourly workspace transfer limits (configurable under `[testers]`): 2 GB per hour
for uploads plus what Jarvis writes into the workspace, and 10 GB per hour for downloads. T0 has no transfer
limit. Both appear as bars beside token usage. A signed-in computer can also list, read, create, update,
rename and delete files in its own workspace through `/gateway/v1/workspace/`, and manage its own hosted
sites through `/gateway/v1/sites`; the server always binds each call to the signed-in account's own
workspace and enforces the same transfer limits. Web chat and CLI conversations stay separate: only the
account, sign-in, limits and workspace files are shared.
A whole workspace or any folder downloads as one ZIP, up to 100,000 files and 10 GB. Its size before compression
counts toward the hourly limit. A ZIP larger than what is left is refused before it starts. Each account sends one
large download at a time (over 50 MB or 1,000 files), and the server four. Workspace ZIPs omit entries with backslashes or colons in their names because Windows treats them as
path separators, drive names or alternate data streams.

In **Usage**, the owner can reset one account or everyone, for all four
counters or one window. See [usage resets and server commands](web-chat.md#usage).

## Workspace artifacts and sharing

Jarvis provides four typed chat tools (`artifact_create`, `artifact_update`, `artifact_list`, `artifact_delete`)
that save reports, plans, code and notes sorted under `artifacts/<category>/` in the user's workspace. For a report
or plan the model gives facts, sections and sources, and `jarvis-tools` builds the page
([ADR 0085](adr/0085-artifacts-are-filled-templates.md)). When that program does not run, nothing is saved and Jarvis
says so. Any other web page is a Site: HTML that reaches `artifacts/` another way is shown as its text.
The terminal client sends the same parts, and your server builds the page. A client from before is told to run
`jarvis update` when it tries to save a page of its own. Markdown, code and notes still work with it.
Jarvis checks artifact titles and paths against outside text before writing. The model can use a path
from the artifact list, but a page cannot choose a document to replace. The list shows only filenames
the artifact tools accept.
In chat, Jarvis writes research and plans as artifacts by default. Every account can preview markdown, sandboxed
HTML and code artifacts, edit them inline, and manage sharing in **Files → Artifacts**
in Jarvis Web:

- **Private** (default): only the owner can view or edit the artifact.
- **Public link** (`/a/<id>`): anyone with the link can view it read-only without signing in.
- **Specific people (whitelist)**: the owner adds Google email addresses or Discord user IDs per artifact.
  Visitors sign in through an isolated view-only flow (`/artifact-auth/{google,discord}/start`) that sets a
  separate `jarvis-viewer` cookie and never grants Jarvis web chat approval or access. Shared views count against
  the artifact owner's hourly download limit.

A link works only for the content you shared. After an edit or replacement, share the new version
from **Files → Artifacts** if you want people to see it.

## Taking access away

- One computer: the tester chooses **Sign out** beside it in **Settings → Account**, or runs `jarvis logout` on it. To stop
  it yourself, pause the account in **Usage**: that stops the web chat and all its computers until you resume it.
- An account: `--revoke` as for the web chat. All its computers stop at once.
- Everyone: a new version of the terms pauses every computer until its owner accepts.

## Editor sessions

Install the CLI and run `jarvis` in a terminal to sign in. Start a local ACP provider with
`jarvis acp`. Existing `jarvis acp --coding` commands work unchanged. The editor
supplies the absolute project folder. To grant local file access, open `jarvis`
in that exact folder, trust it and start a new thread. Losing trust stops access.

- Use text or links to readable project text files. A link passes a relative path
  to the model. Normal file tools read the contents. A missing file, an outside
  link, an image, audio or embedded context rejects the whole prompt. Jarvis
  ignores the editor’s stdio bridge and loads no MCP servers.
- The editor lists the model by family and version when available. Opening or
  resuming a thread checks the gateway’s model list without blocking other
  threads. If that fails, the picker shows Jarvis and tries again after
  a successful reply.
- Choose None, Low, Medium or High in the editor, or start with
  `jarvis acp --effort low`. New threads otherwise use the CLI preference.
  Changes stay in that thread. The gateway translates the selected level into the
  [served model’s effort](models.md#thinking).
- By default, review each edit or command and allow it once or deny it. Commands
  run as your user, outside a sandbox. An editor can answer ordinary prompts
  automatically. A whole-file replacement requires a separate review form.
  If the editor cannot show one, use an exact edit or review it in the terminal.
  Jarvis refuses changes it cannot display safely or in full within 32,768 characters across both file versions.
- Remote changes require separate approval even in a trusted folder.
  `--read-only` blocks changes, commands and previews. In ACP, `--yolo` skips
  command prompts only in a trusted folder.
- Stop cancels a turn. Check any completed edits before continuing. Closing a
  thread releases its tools. The editor can reopen it with the same sign-in,
  project and trust. A new thread starts empty. See [local storage](privacy.md#cli-recovery).
