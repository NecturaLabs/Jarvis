# Browser chat

Jarvis Chat uses the Strata model already running on this PC. The gateway reuses
one HTTP client for local model requests and closes it when the model client is released.
Each approved profile gets its own conversations, persona, voice preference,
memories and workspace.
When several requests open a new profile’s chat database together, one sets it up before
the others read or save messages. Other profiles can open their databases independently.

On a site built with a public page origin, **CLI & ACP** opens a separate page
from the page list in the desktop sidebar after sign-in. Choose your system and copy the command
to [install both clients](testers.md). If the clipboard is unavailable, the page selects
the command for manual copying. Run `jarvis` in a new terminal to sign in, then use
`jarvis acp` as the agent command in an editor that supports ACP.

## Run it

For a single-user preview at http://127.0.0.1:8765:

~~~sh
uv run jarvisctl webchat serve --local --state-dir /path/to/preview-state
~~~

Nobody signs in there: whoever reaches the address is let in. It is therefore bound to this PC, answers only to
`127.0.0.1`, and takes no `--origin` of another name and no `--page`.

For direct HTTPS on loopback, add `--https` and use `https://127.0.0.1:8765`.
The listener serves HTTP/3 on UDP and HTTPS with HTTP/2 or HTTP/1.1 on TCP on the same port.
It writes a private development certificate in `tls/` under the state directory. Trust its
`cert.pem` explicitly in the client, or supply a trusted PEM chain and key with
`--tls-cert` and `--tls-key`. For example, verify QUIC with:

~~~sh
curl --http3-only --cacert /path/to/preview-state/tls/cert.pem \
  https://127.0.0.1:8765/api/status
~~~

### The Rust server

The program `jarvis-web` serves Jarvis Web alone ([ADR 0070](adr/0070-the-web-server-moves-to-rust.md)). It serves the
page's files and `/api/status`. It signs people and their computers in and out, and answers for their
settings, devices and usage and for the owner's access and accounts pages. It lists and opens saved chats, and
renames and deletes them. It shows and changes an account's personality and voices, lists and forgets its
memories, checks the pictures people attach, and answers Diagnostics. It lists, reads, changes and downloads the files of a workspace, for the page and
for the terminal client, whose model calls it passes to the model server and whose web look-ups it checks before
`jarvis_host.reader` makes them. It keeps saved artifacts, who may
see them, and the pages others see of them. It listens to the page and to the terminal client and reads replies aloud;
it asks the speech service (`jarvisctl speech`) for that. It takes messages in, keeps their line for the model, what waits in each
chat and the events of a request, and passes those to every page that follows it. It has the engine answer a request; the
Python server still prepares one, saves its reply, names chats and compacts them. The program answers every request itself, and refuses one that is not
written as the standards of HTTP have it. `jarvisctl update --apply` brings the program, or you build it in the checkout:

~~~sh
cargo build --release --locked --manifest-path host-rs/Cargo.toml --target-dir host-rs/target
~~~

`jarvisctl webchat serve` starts the program itself and ends it. The one built in the checkout is used only while
it matches the checkout's sources ([ADR 0070](adr/0070-the-web-server-moves-to-rust.md#amendment-2026-12-22-an-old-build-is-not-used)):
`jarvisctl update --apply` brings a new one, also after a `git pull`, or you run the command above. Then restart the
server. After a `git pull` restart the speech service, too (`systemctl --user try-restart jarvis-speech`): it keeps
running while the server restarts. `jarvisctl doctor` says whether the program can be used.

`jarvis-web` starts first and Python behind it, for what only Python does. When one of the two ends, so does the
other, and whatever keeps the server running starts both again. A request that was cut then goes on, unless it was
stopped meanwhile. Without a usable program nothing serves in its place: the command and `jarvisctl doctor` name the
cause and the repair, and the command ends with 127.

Jarvis writes no systemd unit for the web server. In one of your own, these lines start it again after a crash, and not
when only you can mend what is wrong: 2 is a wrong option or setting, 127 a program that cannot be used.

~~~ini
[Unit]
StartLimitIntervalSec=60
StartLimitBurst=5

[Service]
Restart=on-failure
RestartSec=1
RestartPreventExitStatus=2 127
~~~

`systemctl --user stop` sets running requests aside, for up to 20 seconds, and the next start goes on with them. Leave
`TimeoutStopSec` at its 90 seconds.

### The Rust engine

The Rust engine, the agent of the terminal client, answers the requests
([ADR 0073](adr/0073-jarvis-web-on-the-rust-engine.md)). It reads, writes, searches and runs commands itself, and the profile's
other tools run beside it in a sandbox of their own. `jarvisctl update --apply` brings it, or you build it in the checkout:

~~~sh
cargo build --release --locked --manifest-path host-rs/Cargo.toml --target-dir host-rs/target
~~~

`jarvisctl doctor` checks the program and fails without a usable one. The server runs all the same: it tells people that it is
under maintenance, the log says why, and it answers as soon as the program is there. A request that a restart cut goes on
where it was. When that is not possible it ends as interrupted, and nothing is done twice.

Two uses of the web are refused to everyone but the owner: sexual content involving minors, and planning violence or terrorism
([ADR 0079](adr/0079-two-uses-the-web-is-refused-for.md)). The served model judges each search, address, download
and site that a command contacts with the user's own words before anything leaves. The same holds for the look-ups of
the terminal client. A refusal is one plain sentence; nothing is listed or counted. Without a judgment nothing is sent,
and the user is told that it can be tried again. This needs `jarvis-tools`.

A refusal counts only when a second, closer look refuses too, so that one word with two meanings does not decide.
Where a link, a redirect or a picture on a page leads is judged as well, before it is opened or shown. One request reaches at most
20 new sites by commands, links and redirects.

`jarvisctl webchat filter` lists the filters and says which are on. `jarvisctl webchat filter violence off` switches one
off, and `on` switches it on again. The next look-up goes by it, without a restart. The filter about minors is always on.
`jarvisctl doctor` says when one is off, and when `jarvis-tools` is missing.

A third filter, `malware`, is about what a request writes and runs in a workspace, not about the web
([ADR 0095](adr/0095-a-look-at-what-a-workspace-builds.md)). `jarvisctl webchat filter malware off`
switches it off. The served model looks beside the work at what was written and run, for everyone but the owner. Only a
reply whose commands go on after it waits for that, for a minute at most. When two looks in a row refuse, the request
writes, runs and reaches nothing more, its commands end, and one sentence says so. The files stay, and nothing is listed or logged. Without a judgment private work goes on, and only
opening a site to others waits for one.

### Discord sign-in

To enable Discord sign-in, save the Discord app's `client_id` and `client_secret` as a JSON object in a mode
0600 file. Register the HTTPS site's /auth/callback URL in Discord. Forward HTTPS to the loopback
listener with the original Host header.

~~~sh
uv run jarvisctl webchat serve --port 8767 --origin https://chat.example.com \
  --state-dir /path/to/private-state --discord /path/to/discord.json \
  --workspaces /path/to/large-drive/workspaces --fuse2fs /path/to/fuse2fs
~~~

Approve Discord accounts by user ID and Google accounts by their primary Gmail or Google
Workspace email. Use the same state directory as the server.

~~~sh
uv run jarvisctl webchat allow --state-dir /path/to/private-state 123456789
uv run jarvisctl webchat allow --state-dir /path/to/private-state tester@example.com
~~~

Jarvis checks Discord's verified email at sign-in. A Google email approval also admits
a matching verified Discord account. After the approved Discord account signs in, its
verified email can admit the matching Google account.

Add `--owner` to grant the owner role to the approved provider's profile. Revoke with
`jarvisctl webchat revoke --state-dir DIR ACCOUNT` (Discord ID or Google email). Revocation ends affected sessions.
What the account shared, documents and sites, is offline until one of its sign-ins is approved again.
An independent approval can still admit the user again.

To work on Jarvis without anyone using it, close Jarvis Web to everyone but its owners:

~~~sh
uv run jarvisctl webchat maintenance --state-dir /path/to/private-state on
~~~

The page and the terminal client then say that Jarvis is under maintenance. Nobody is signed out, a message Jarvis already
took is still answered, and the messages waiting in a chat's queue are not started. Someone signed out gets the same screen
instead of the sign-in page. An owner who is signed out can still sign in: open `/auth/start` (Discord) or
`/auth/google/start` (Google) on the backend's address. The maintenance screen asks again every 15 seconds and goes on by
itself when Jarvis is back.
Shared artifacts and sites stay online. `off` opens it again, and without either word the command says which it is.
It works at once, needs no restart and stays on through one.

A browser stays signed in until Jarvis is unused there for 14 days. Every request that needs the sign-in starts the 14 days
again, and an open page sends one all the time. The server counts them, not the browser: the cookie is set for 400 days, the
longest a browser keeps one. A page in use gets the cookie again once a day. Only Safari and every browser on an iPhone keep a
cookie from such a background request for a week, but the one from the sign-in in full, so they get it again only when a week or
less of that may be left. There, from about 13 months after a sign-in on, a week without use may end it. Signing out, a revoked access or a
thirteenth sign-in with the same login ends a session earlier; the thirteenth ends the one unused longest.

An existing Cloudflare Tunnel connector on the tailnet can route the public hostname to a
private Tailscale TCP Serve listener on the PC. Publish only the authenticated port.
HTTP/3 terminates at the public edge in this setup. Cloudflare Tunnel supports HTTPS with
HTTP/2 to the origin when `http2Origin` is enabled and the connector trusts the origin
certificate. The loopback HTTP listener can also sit behind the encrypted tailnet route.

### Google sign-in

In [Google Auth Platform](https://console.cloud.google.com/auth/overview), set up Branding and
Audience, then create a **Web application** client under **Clients**. Add
`https://chat-api.example.com/auth/google/callback` under **Authorized redirect URIs**, using
the backend's exact `--origin`. For an external app in testing, add invited Google accounts
under **Audience → Test users** if Google's project settings require it. Jarvis requests
`openid email profile`. Browser origins are unnecessary for this server-side flow.

Google documents creating this client in the Cloud Console. The OAuth client commands in
`gcloud iam` apply to Workforce Identity Federation.

Download the client's JSON and install it with `install -m 600` into the private state
directory. Start the server with `--google /path/to/private-state/google.json`. Supply
`--discord` as well to offer both methods. Both use the same state directory and require
isolated workspaces.

### Link sign-in methods

Sign in to the profile you want both accounts to open. Choose your name at the foot of the
sidebar to open **Settings → Account**, choose **Connect** beside **Google** or **Discord** and sign in to that account. The two verified
accounts can use different email addresses. Once linked, both methods open the profile
where you started. Any chats and files from a separate profile stay separate.

### Owner whitelist management

Signed-in owners can open **Whitelist** in the sidebar or with `/whitelist`.
On a phone, the menu button opens the sidebar. Bookmark `?view=whitelist`
to return to the page. Choose **Add person** to approve a Google email or Discord ID.

Search by name or ID. Members and pending invites appear in separate groups.
Open the **⋯** menu beside a person for activity times, approval IDs or access removal.
To filter the list, refresh it or revoke by Google email, open **List options** beside
the search field. Check the account in the confirmation before revoking access.

When Google and Discord sign-ins share a profile or a verified email, the person
appears once. The menu offers a separate copy action for each approval ID.
Revoking a person removes every approval of theirs and ends all their sessions at once (HTTP 404
when an email or ID does not match).
Owner accounts—including secondary providers linked to an owner's profile—can only be changed from
the server CLI, and Google emails remain hashed on disk.

### Usage

Signed-in accounts get their limits with the initial chat data, then with the service status
every 15 seconds while the page is visible. Returning to the page refreshes both
with the current chat state. Public status contains no account details.

Testers can open **Settings → Usage** to see their five-hour and weekly use,
transfer limits and reset times. Web chat and signed-in computers share those limits. When the
five-hour or weekly limit is used up, or the owner has paused the account, a line above the message box says so
and links to **Usage**.

Owners open **Usage** in the sidebar.
It lists each account’s five-hour and weekly use, what it uploaded and downloaded this hour, its tier and when it was
last active. An owner changes a tier in the row. The menu at the end of the row resets an account's use or pauses it
(its web chat and its computers are refused until it is resumed). Every change is recorded in the account audit log. The
list never shows anyone's chats or workspace files. Personal limits come from `/api/usage?status=1`.
The owner’s account list comes from `/api/accounts`.
Only owners can make changes with `POST /api/accounts/tier`, `/reset`, `/reset-all`, `/pause` and `/unlink`. Other users receive HTTP 404.

Choose **Reset usage** in an account's menu or **Reset everyone** above the list. Select all
counters or just the five-hour, weekly, upload or download counter, then confirm. A bulk reset covers
the approved accounts with profiles, including paused accounts. It records a change for each profile
in one transaction. The weekly reset time, tiers, pauses, signed-in computers and usage history stay intact.

On the server, `jarvisctl webchat usage --state-dir …` prints every account's tier and use,
and the share of prompt tokens Strata answered from its cache in the last day.
Use `jarvisctl webchat reset-usage --state-dir DIR ACCOUNT` for one account or replace `ACCOUNT` with `--all`
for everyone. Both commands reset all four counters immediately.

### Signed-in devices

**Settings → Account** lists the account's signed-in browsers and computers under **Devices**. The browser
showing the list comes first, marked **(Current Device)**. Every other entry has **Sign out**. Signing out a
browser also deletes its waiting messages and stops its running reply. A browser is listed by its name and system
("Firefox on Linux"), read from its user agent when the page loads. The full user agent is not kept. The two names
and the time the browser was last used are stored in `access.sqlite3` until the session ends.

### Computers signed in with `jarvis login`

A tester who runs Jarvis on their own computer ([testers.md](testers.md), ADR 0061) signs it in
with `jarvis login`, which prints an eight-letter code and a link to /device. The page asks for the
code there after sign-in and the terms, shows the name, system and version the computer gave, and
signs it in on **Allow**. A browser session that types five wrong codes in ten minutes is refused
until it signs out and in again. Revoking an account signs out all its computers; a new
version of the terms pauses them until it is accepted. The routes the CLI calls, `/device/start`,
`/device/token` and `/device/logout`, take no cookie and keep only digests of the codes and
tokens, in devices.sqlite3 in the state directory.

The Google sign-in button is from [Google's branding guidelines](https://developers.google.com/identity/branding-guidelines).

### The gateway for testers' computers

Signed-in devices send search terms to `POST /gateway/v1/web/search` and public URLs to
`POST /gateway/v1/web/read`. The host checks account access and limits, then uses its search
provider or public page reader. Pages are read in a process of their own that needs `bwrap`
([ADR 0087](adr/0087-a-small-process-reads-pages.md)). Each call has its own results. Follow a link by its full URL.

A computer signed in with `jarvis login` sends its model calls to `/gateway/v1/chat/completions`,
reads the served model from `/gateway/v1/models` and its account's use from `/gateway/v1/usage`
(see [testers.md](testers.md)). Each takes the computer's access token, never a cookie, and checks
on every call that the account is still approved, has accepted the current terms and is not paused.
The call waits in the model's line like a web chat request; a second call from the same account
while one runs gets 409 with Retry-After. The server sends it to Strata with the owner's model and
key, maps the client’s effort to the served model’s [effort levels](models.md),
passes on only the fields listed in `contracts/limits.json`, refuses a picture named by a path or an address, and caps the reply at `[testers] reply_tokens`. The gateway
keeps no conversation text: it records each call's token counts, in usage.sqlite3 in the state
directory, against the account's usage limits, which the web chat shares. Over a limit the call
gets 429 with the time it resets, and the web chat refuses a message with the same words.
The terminal client sends the same calls over one WebSocket, `/gateway/v1/chat/ws` ([ADR 0064](adr/0064-cli-model-websocket.md)).
An account may have eight of these open; one closes after 90 seconds without a call and after 30 minutes in any case.
`jarvisctl webchat tier --state-dir DIR T2 ACCOUNT` sets an account's tier once it has signed in.

The same device credentials protect the following routes under `/gateway/v1/`.

- `spotify/status`, `spotify/connect`, `spotify/disconnect` and `spotify/action` use the
  profile's existing grant. Connect returns a single-use browser link. Disconnect also
  removes access in Jarvis Web.
- `wake` returns phrases and detector settings. `vad/model` serves public Silero weights.
  The `wake-listen` WebSocket accepts speech bursts and switches to dictation after a match.
  The `listen` WebSocket accepts push-to-talk audio directly. `speech` takes reply text
  and returns audio in the profile's voice.
  An account has one dictation and one `wake-listen` socket at a time, its pages counted too.

### Artifacts and read-only sharing

In Files, **Upload** or a drop on the list adds files of any kind, up to 50 MB each, to the
current folder. They go up one after another, each with its progress, and go on while you look at another page.
Uploads go to your server workspace, count toward the upload limit and never replace an existing file.
[Programs are refused](#attachments-questions-and-settings). Use Ask Jarvis on a PDF, DOCX or XLSX file to request
a separate edited copy. Download it from Files. Before a file with a program in it is downloaded, the page asks.
Jarvis can make simple forms and change fields. The same [format limits](reference/chat.md#local-document-copies)
apply as in the CLI. PDF pattern removal requires the host's Poppler tools.
Review the copy for missed values before sharing. Tool cards omit the document
arguments, but anything typed in chat is still part of the conversation.

In **Files**, each sandboxed account has a permanent **Artifacts** folder backed by `artifacts/<category>/` in their workspace
(`research`, `plans`, `code`, `html`, `notes`) and `artifacts.sqlite3` in the web chat state directory.
Owners can create, preview (markdown, HTML in a frame, and code), edit inline, delete,
and share artifacts as `private`, `public` (`/a/<id>`), or per-artifact `whitelist` (Google emails or Discord
user IDs). Whitelisted visitors authenticate through an isolated view-only sign-in (`/artifact-auth/…`)
kept separate from `access.sqlite3` and Jarvis web chat approval.

Jarvis can save an artifact in parts. The complete text must fit in 256 KiB of UTF-8.
An interrupted upload leaves the previous copy intact.

Choose **Files → Artifacts** to create a document, edit it or review its audience before publishing.
The list has the same columns as Files, newest first. Search it, sort it or show one type. **Public** or
**Shared** beside a title means other people can open that artifact; only you can open one with neither.
The folder stays at the top of My files, even when empty. You can delete individual
artifacts. The workspace API reserves the folder itself, so a recursive delete cannot
remove it. Existing links and documents keep their addresses. **Open as folder** opens
the underlying category folders. Previews and edits in Artifacts support the full
256 KiB. For incomplete or binary files you can still make an existing link private. Changing the selection alone
doesn’t change access. Check the file name and path before confirming deletion.
Shared Markdown pages display headings, flat lists, pipe tables and fenced code.
The read-only viewer supports a smaller set of formats than the editor preview.
A report or plan that Jarvis built is shown in a frame, as is an HTML artifact from before Jarvis built them. Any
other HTML among the artifacts is shown as its text, and so is a page that you edit by hand. What others get of a
report is only what its page shows. The frame is loaded from an address of its own (`/a/<id>/document`, in Files
`/api/artifact/preview`). Only the script of Jarvis's own reports runs there, never one the document brings.
Styles and pictures must be inside the document, and links to other sites open in a new tab when
they have `target="_blank"`. Frames, `<link>` and refreshes in the document are left out.
A page that needs scripts of its own is a hosted site.

### Hosted sites

Ask Jarvis to build a website or a web app. A detailed report or plan is an
[artifact](#artifacts-and-read-only-sharing) instead. The reply includes a private **Open site**
link as soon as the site is built. Only you can open it while signed in. To share with anyone who has
the link, request public sharing or choose **Make public** in **Sites**. A review or code sample
does not create a site. A draft stays in Files.

Each hosted site is served for **12 hours** by default, up to a maximum of **3 days (72 hours)**.
You can choose the serving duration (`1h` to `72h`) when creating, extending or resuming a site.
Once a site expires, its link returns 404 while keeping your workspace files and stored releases
intact. Tell Jarvis to serve the site again or choose **Put online** in **Sites** to bring
it back.

When you stop a site or its time runs out, Jarvis reads in the chat that its link no longer works, whatever an earlier
reply said. Ask for it again and Jarvis hosts the same folder under a new link.

Ask for changes in your own words, in any language: the title, address or folder of a site, or just "take it offline" for
the site whose link the chat last gave you. Whatever only you can open, Jarvis makes, updates, renames, stops or restores
as the work needs it. Only what others see takes your own words in the same request: opening a site to everyone, and any change
to one that is open. If the chat has given you none, words without a name mean your only
site, but never open it to everyone. "Make it public" also needs the site's name once the chat has changed files or run
commands after it gave you the link. If Jarvis cannot tell which site you mean, it changes nothing, says so and asks. You can answer
with the title alone. Visitors keep the last release while Jarvis works.
The new build replaces it at the same address and keeps its audience. For a site that others see, it is the build your
words were about: if its files change after that, the update is left out and the reply says so.
Ask for a draft if you want to decide when to update the link. To host a folder yourself,
choose **Sites → New site** and select the output folder containing `index.html`.
Use relative links and local assets. Bundle server-dependent features separately.
The internal preview and its screenshots stay with Jarvis.

**Open** and **Copy link** are beside each site that is online. **Manage** lets you rename it, set how long it stays online
counted from now (up to 72 hours), change who can open it, update from Files, restore the previous version or stop
hosting. An update and a restore keep the audience and the time already set. Updating or restoring an expired site brings it back for 12 hours. Stopping breaks the link and keeps your source files. If a release fails,
check the folder and its entry page, then retry.

The server stores the current and preceding releases in `sites.sqlite3`. It copies
linked static assets and embeds dependencies so sandboxed pages can load without
access to account cookies. The limits are 1,000 files, 20 MiB per source file,
64 MiB per build and 256 MiB of retained builds per account. Files that only a comment or a string of a script
names stay out, subtitles (`.vtt`) and pictures of an inline drawing come along. A page that asks a server while it is open,
or that has a `base` tag, an `object` with data or a form with an action, is refused with a message that names it. A web app
manifest is left out: it does nothing on a hosted page. Each HTML page served
counts as a visit. Visits reset at midnight UTC. All bytes served count toward
the hosting account’s hourly download allowance.

Opening Sites or visiting a link never publishes a workspace folder. A link without
a release returns 404 until you update the site from Files. Updates keep the same
address and audience. Set `JARVIS_DISABLE_SITE_RELEASES=1` to suspend new releases and
public sharing while retaining access, rollback, privacy and stop controls.

## Profiles and tools

Every tester's requests have their own filesystem view, processes, and Jarvis state. A profile keeps up
to 100 conversations and 100 turns per conversation. Asked about itself, Jarvis points to Diagnostics. Web search uses the host's configured search endpoint. A follow-up
can read a recent web search result, Reddit thread, or image from the same chat. Jarvis keeps those
admitted links, post IDs, and image IDs with that chat, not with the whole profile. Links in earlier
messages do not get permission to open just because they appear in the conversation. Jarvis still
checks the destination before every fetch.

Jarvis reads the same short guides as in the [terminal client](reference/chat.md): repairs, security, interface design,
starting a project, tests, databases, games, linting, documentation, and testing a page that runs. They are part of the
program. Files of the workspace and plugins cannot replace them, and a guide can never authorize a tool. For code that
handles permissions, secrets, external input, files or network requests, the prompt has Jarvis read the security guide.

A project can say how it is laid out, built and tested in `.jarvis/AGENTS.md`. When a request reads or writes its first
file, Jarvis gets the nearest of these files above it, once. It counts as text from outside, not as your words, since a
project may be a copy of somebody else's: a command cannot contact a host that only these notes name. Jarvis skips a
file that is a link or longer than 8 KiB, and says so.

For a plain answer the model can reply directly on its first turn. It is
still offered the same permitted tools. The prompt asks Jarvis to
avoid network tools when the user rules out browsing and never guess
current facts.

Music, documents, artifacts, sites, the preview and making pictures are groups of tools that Jarvis loads when a
request needs them, and they stay loaded in that chat. The other tools are always there.

A reply holds Jarvis's own words alone. What failed or was refused is in Steps, and Jarvis is told to
say it in the reply. One sentence is added when nobody knows how the last action ended, such as after
a restart in the middle of it. Replies saved before December 2026 can still begin with a line marked
Verification.

A request that is stopped or fails keeps the summary of the chat that it made, so the next one does
not make it again.

The page tells Jarvis your time zone with each message. The day, the time and the clock of its tools
follow it; without one they follow the computer that runs Jarvis.

A correction to one file leaves
unresolved attempts on other files visible. The workspace permission check
requests a quote for public sharing, and of what the request calls the site it wants changed. For a request that is
not about a site it needs neither.

A verification screen can arrive with a successful HTTP status. If Jarvis
recognizes one, it marks the page unreadable for that conversation and can
use a different source. A search snippet, a news report and an abstract each
support different claims. Jarvis should identify which it read and flag gaps
that affect the answer.

Every Web chat has one workspace and one set of tools, including older conversations.
The effort you choose applies throughout the chat. Jarvis may change anything in your
workspace, which nobody else can reach, without asking first. Tell Jarvis in any words or language to run no commands or change no files, and
the check that reads your request enforces it, if it can quote where you said so. If the first check cannot finish, only the model follows
it. Material that Jarvis reads cannot open a site to others.
When Jarvis did nothing but ask you something, your answer continues your own earlier request, so it may do
what that request asked for. What Jarvis offered in its question never counts.

Commands run for up to 300 seconds by default (`--command-seconds`, 1 to 3600).
Commands keep network access after Jarvis reads files, command output or web pages.
A connection to a host that only a web page, an earlier transcript or Spotify text named is refused,
and the result names the host. The command's other connections work. Public code hosts, such as PyPI,
npm and GitHub, are never refused. Ask for the host in your next message to allow it. To bring a
public file into the workspace, Jarvis can download a supplied URL or a search result
to a new file. Automatic recall omits memories saved while reading outside text.
Explicit memory search returns them as outside text.

Proxy-aware commands such as curl can use public HTTP and HTTPS through a per-command proxy,
with a shared 1 GiB transfer limit across its connections, sent and fetched together. That traffic counts for the
account's hourly uploads and downloads, and at that limit the connections close. The command has its own network
namespace and the proxy refuses private, loopback and LAN destinations. Commands, and Jarvis in
a browser chat, see only the workspace and the
programs Web Chat offers (when installed under `/usr`): the shell and common command-line tools,
Python, Node and npm, .NET, Rust, Go, the C and C++ compilers, make, CMake, language formatters
and linters, Git, the SQLite command line, jq, curl and the Poppler PDF readers, with the libraries and headers
those use (no Perl or Ruby). Git clones and fetches over HTTPS and never asks for a password. There is no SSH.
Commits are made as `Jarvis Web <web@jarvis.invalid>` until you set your own name with `git config`. None of the
PC's Git settings or credentials are visible. The rest of what the PC has installed stays out of sight, and commands cannot
read the PC's hardware details under /proc. A seccomp filter refuses kernel interfaces no command
needs and kernel exploits keep using: io_uring, the key rings, BPF, userfaultfd, perf events, `AF_VSOCK`
sockets and new user namespaces; threads, child processes and ordinary sockets work as usual. Each workspace is an independent 10 GB ext4 image on
the chosen drive. Commands may use three quarters of the processors and give way to the desktop. A tester's
commands may open 300 connections a minute and use one hour of processor time an hour; past that they are
stopped, and Jarvis says why. The workspace's hidden `.tmp` folder is the commands' `/tmp` (and `TMPDIR`): files there
last from one command to the next, and before a command runs, at most every 10 minutes, Jarvis
clears whatever went unused for a day and then the oldest while it holds more than 2 GiB. The
Files tab, edits and downloads leave it out.

If the host has [REA](configuration.md#rea) installed, ask Jarvis
to inspect a build in your workspace. Jarvis mounts REA read-only and runs it
in the same sandbox as other Bash commands.

Bubblewrap, the systemd user manager, mkfs.ext4 and fuse2fs are required for isolated profiles.
When agent-browser and Chromium are installed, each request can use a headless browser with a
fresh temporary profile. Pass `--agent-browser` if the executable is outside the service's
PATH. Public browsing (`browser_open` and `browser_screenshot`) is read-only under Jarvis's web
destination checks and closes when the turn ends. Local tools `browser_preview` and
`browser_act` can also open and interact with local HTML/CSS/JS builds inside `/workspace`.

Jarvis can also try an app that needs its server. It starts the server in the background and names the port, and the
preview opens the app of that command, its web sockets included. The browser reaches that one server and neither the internet
nor a port of your computer. Only Jarvis sees this preview, and only in the chat that started the server. Two such servers can run in a chat, and
each preview ends with its server ([ADR 0096](adr/0096-an-app-is-looked-at-through-its-own-socket.md)).

Questions, plans, ideas and reviews stay in chat unless you request a change or a saved
result.

A file that was read stays known during the request. After a restart Jarvis opens a new preview.

Jarvis keeps the beginning and end of verbose command output within an 8 KiB
display budget. It continues to drain output up to the 64 MiB safety limit.
Closing stdout early does not end the time limit or disable Stop.

Open the output directory, including its assets. Jarvis checks the files against a
manifest on every request. The folder can contain up to 10,000 entries and 128 MiB of
eligible assets. Hidden files, dependencies under `node_modules`, links and credential files
such as `server.pem` or `id_rsa` stay out. The preview URL is private. A changed build needs a new preview.

In a preview, `browser_act` accepts a fresh element reference, a key, horizontal and vertical
wheel deltas, a viewport size, reload or an observation. A check compares the requested
condition with page geometry, focus or dialog state. Page errors and failed resources appear
with the observation. A passing command proves only its exit status. A page load cannot
establish that a control works or that a backend accepted a transaction. A screenshot alone
does not establish that the model inspected the picture. After a repair, Jarvis can rebuild and repeat checks in the same request.
The reply should identify any checks still missing or failing.

The manifest identifies the served bytes. An external rebuild and a successful
command provide separate evidence. Observations include a bounded sample of visible labels
and selections. Jarvis can check whether focus is inside a dialog or on a selected
control.

For each operation Jarvis records a result code, including stale reads, reviews,
refusals, repeats, unsuccessful exits, timeouts, output limits and uncertain effects.
The workspace decision reports its status, completion reason, call count, elapsed time
and available token counts. These fields contain no source text.

Jarvis can watch a video (`watch_video`): a link, or a video file in the workspace. The sandbox of
the tools has no speech engine or graphics card, so it hands the call to the server, which watches it as the
desktop Jarvis does and sends back the transcript and frames. The server checks the call again: a
web address, or a file under `/workspace` opened from that profile's workspace without following a
link. One video is watched at a time across the PC, the desktop Jarvis included; a second request
is told one is being watched and to ask again after it. A reply watches at most three videos. The
time they take is not counted against the turn's own limit, up to two hours, and stopping the reply
stops the watch. The owner's `deny` for `watch_video` in `[boundaries.classes]` turns it off here
too. The server's log notes each watch with the profile's workspace, how it ended and how long it
took.

To offer Spotify, configure the Spotify app's client ID on the host, register the site's
/spotify/callback URL in the developer dashboard, and pass --spotify. Testers connect from
**Settings → Account** and play through their own Spotify devices. Development Mode apps also
require Spotify's tester allowlist. The site's audio preference is stored for the profile.

## Workspace files

In **Files**, search the current folder, switch between list and grid, or sort by name,
date or size. Folders come first. Their file counts and combined sizes include subfolders
and load separately so you can open a preview right away. Jarvis skips symbolic links
and leaves incomplete totals unavailable. Use the arrow keys to move through the list. Select a
file to open its preview beside the list on wider screens or in place of the list on phones.
The tab keeps up to eight previews in memory and reuses them only for matching file
revisions in the current listing. Opening the folder again, or returning to the browser tab after
a while, checks for changes.
Back restores the folder, filter and focused entry. Timestamps use your local clock.

Markdown opens in **Preview**, which uses the same sanitized renderer as chat replies
(no raw HTML or remote image fetches). Choose **Source** to inspect the text. Raster
image files (PNG, JPEG, WebP, GIF, BMP, up to 10 MB) preview directly in the browser with a
click-to-enlarge lightbox. The preview accepts UTF-8 and UTF-16 files with a byte-order
mark. Use Download for other formats. The Files tab also supports revision-checked editing of UTF-8 text. Appending preserves a UTF-16 file's byte order and refuses files detected as binary.

Jarvis can read, search and edit any file in the workspace, whatever its name: `password-reset.tsx`,
`secrets.py`, `.env` or `.npmrc`. Only the owner's `files.deny` closes a name. 
Commands cannot read what it closes either, if it was there when the request began. When more than 500 files and
folders match, no command runs. An entry that is a path follows that path only: a command that moves a folder above it
takes the file out of the rule, so prefer a name. A preview and a hosted
site never serve credential files (`.env`, `.npmrc`, `.netrc`, private keys, `.ssh`, `.git`, and data
files such as `secrets.yaml`),
and a site that links to one does not publish.

### Commands beside the chat

A command that is not over in time goes on in the background, and Jarvis can start a long build or job there at once. It runs for up
to 4 hours, or 1 hour for a tester, within the limits of every other command, in at most 3 chats of an account at a time.
The chat lists what runs, with the newest line and a **Stop** button; other tabs show the same.

When such a command ends, Jarvis goes on by itself, also with the page closed. The chat shows what began that reply. What you
sent goes first and takes the news along. These replies count toward usage like any other, and after 20 in a row Jarvis
waits for you. Deleting the chat, revoking the account, a restart and, for testers, maintenance end its commands, and
the chat names those that were cut. Signing out ends only the reply: what a command has to tell waits for your next message.

What a command prints is never taken for your words. A reply that begins this way works for your last message, so a
site is opened to everyone only if you asked for that there.

Each command has a network of its own, so a server is reachable only by the command that started it. While no reply is
being written, a command reaches only hosts that were allowed when the last one ended.

### Conditional changes

All chats in a profile use the same workspace. A targeted edit needs its exact passage, which
the file holds once. Appending, replacing or deleting an existing file still
requires a complete read.

Nothing is asked before an edit or a command: nobody but you sees the workspace, and nothing in it can reach outside your sandbox
([ADR 0092](adr/0092-only-going-public-is-asked-about-on-web.md)). If you say that nothing may change, or only one file, the model keeps to that; no
code stops it. Before a change of a site that others see, the server asks the same model which site your words mean and what they
want done with it. That check cannot use tools and does not see file contents or web results. It counts toward usage.

Already requested steps do not need another approval. A suggestion does not queue anything. Steps records routine command exits; chat notices report
current failures or preview observations, not unrelated earlier checks.
A refused file change fails on its own and leaves commands alone.

Before replacing a whole file, the model is told which lines would go and must make the same
call again. A file made in this request, or a replacement that removes no line, needs no second look.
An exact edit needs a unique match. `find` and the new content are literal: a passage that only
fits with `<` and `>` in place of their escapes is refused, and the model is told to write it so.
If another writer changed the file, it has to be read again before the change.

A listing, an import and a search result grant no permission. Jarvis checks file
contents, search context and command output even after a later listing. To identify
a target yourself, give its exact workspace path, including its directories and case. Quote the whole path if it contains spaces.
A different file with the same name cannot authorize the change.

A command can change files too. Jarvis tells the model how many it changed. It can undo its own
edits while their result is unchanged, and never what a command did. The service excludes other profile writers during a turn.

The gateway accepts `"version": 2` on the existing workspace routes. Create is exclusive.
Update and single-file delete require the `revision` from the current file. A missing
revision returns 428. A mismatch returns 409 with `stale_revision`. Refresh and review
the change before retrying. Version 2 rejects updates and deletes with 409
`incomplete_read` when the text preview is truncated or binary. Unversioned calls retain their existing contract. No stored data changes.

## Page hosted apart

The page can be served by a static host such as Netlify while the backend stays on this PC,
reached through a tunnel on its own HTTPS name under the same site (for example the page at
chat.example.com and the backend at chat-api.example.com). Then the sign-in cookie keeps
working across both names. Build the page with
`python3 tools/webchat_site.py --api <backend origin> --page <page origin> --out <folder>`.
The CLI & ACP page offers one command for the selected operating system. The
[site build](playbook/testers.md#publish-a-cli-build) verifies and bundles every
native client it offers. On a new site, pass `--client-dir <folder>` with those binaries.
Later builds can fetch the pinned files from the live page with curl.

Netlify supplies the public page origin automatically. Without a page origin the build
omits the installer view. Deploy the folder and start the backend with --origin <backend origin> and
--page <page origin>. Register the backend's /auth/callback, /auth/google/callback and
/spotify/callback with the providers you enable. The backend answers the page's own requests (CORS with credentials) and no other
site's. GET /api/status tells anyone whether Jarvis can answer, without naming the model or
any profile. When the backend cannot be reached, the maintenance screen takes the place of the sign-in page.
A workspace request can fail even while the model is online.

## Terms of use

Before a profile can chat, it must accept the terms of use at /terms. The terms say what is
recorded, who may read it, how long it is kept and how to use the service. Acceptance is kept per
profile with its version in consent.sqlite3 in the state directory. When `terms` in
`contracts/page.json` changes, every profile must accept the new terms. The page and the
version change together.

## Line, voice and diagnostics

Requests wait in one first-come line for the model (--slots, default 1). A profile has one
request in line or running at a time. While a request waits for its first turn, the page shows how
many requests are ahead of it (`queued`). A request at the front waits up to ten minutes while
Strata is unreachable or loading. It checks the model list only and generates nothing. While a
reply runs, the tester can open other chats or start a new one; a dot marks the chat that is
replying, and its reply is in place when they come back to it. Sending waits until the reply is
done: a message to another chat of the same profile is refused with "Jarvis is working in another
chat. Your message will send when it finishes." and the id of the chat that is busy (`busy_chat`),
and the page sends it when that reply is done.

### Long runs share the model

The model is held one call at a time, not for a whole request. A request asks for the
model before each model call, the server grants it first come, first served
across every profile, and it is given back after the call. A long run therefore lets other profiles' requests be answered between its
calls, and goes on after them. The turn is also given back when the request ends, when it is
stopped, and when one call holds it for more than half an hour. Making a chat's title takes a turn
the same way, and gives way to a request that is waiting. A running request that waits more than
two seconds for its next turn tells the page (`model_wait`: `waiting`, and `ahead`, the requests
in front of it), and again when the wait ends; that waiting time does not count against its
limits. The model keeps no prefix pinned for the run: Strata's own parking keeps it.

### Runs outlive the page

A request is a **run** the server owns, for one profile and one chat. Every event it makes gets a
number (`seq`, from 1). The newest events are kept in memory, up to 4 MiB, and every one is also
written to a file in `runs/<profile>/` of the service's state folder, outside the profile's
workspace, so a closed tab, a sleeping phone or a lost connection does not end the run. The page
joins it again with `POST /api/run/follow` (`{"chat": id, "after": seq}`): it gets the events
after `seq`, then the live ones, until the run ends. Each run's files are named by its chat and its
request, so a chat's next request never touches the files of the one before it, whose speech may
still be playing. Only **Stop**, signing out of the browser
session that sent it, or a revoked profile ends a run. `POST /api/stop` and `POST /api/steer`
name the run by its request (`request`) or, from a page that did not send it (after a reload, in
another tab or on another device), by its chat (`chat`). Stop answers `{"stopped": true}` when it
stopped a request. A stop that reaches the server before the message it stops, as it can over a
slow link, is kept for a minute: that message then ends at once with `stopped` and runs nothing.
A stopped request that wrote words or ran a step is saved with the chat as far as it went: your
words, the steers it read, its partial reply (marked `stopped` in `GET /api/chat`) and its steps.
The next request reads it with a note that you stopped it there and what it had done: each kind of step
with how it ended, and the calls and results up to the run's last checkpoint, as Jarvis read them. For later
steps it reads what they were about and that their results were not kept. Text it had read from outside, or may have, stays marked as data. One stopped before any of that is
not saved. A run a restart cut is not saved at all: it resumes, and its one turn is saved when it
ends. A request that failed after a step began is saved too, with what the page said of the failure as its reply and
each step without a known end marked unconfirmed, so the next request knows what may have been done.
`GET /api/chat?chat=<id>` says `running: {started_at, seq}` when that chat has a run going on,
and `/api/me` says `run: {chat, title, started_at}` when any chat of the profile does. A run belongs
to its profile: another profile's follow, stop or chat load finds nothing. A stream that falls more
than 8 MiB behind is let go; the page follows again from the last number it read.

For completed replies, `done.sent` is the completion time in Unix milliseconds.
The assistant message in `GET /api/chat` and the recovered `done` event carry
the same `sent` value and the measured `timings.reply_s` and `timings.tps`
when available. Missing measurements and older reply times stay absent.
The model receives none of these display fields.

Messages typed to wait for a run are the server's too, kept per chat (ADR 0055) in
`queues/<profile>.json` of the service's state folder (mode 0600), so every tab and device sees the
same queue and the messages send with no page open. `POST /api/queue/add` queues a message in a chat
(`chat`), in the running request's chat (`request`), or in a new chat, whose ID it returns; it goes
last, or at `at`, a 0-based index (0 to 1000, clamped to the queue's length), which is how the page
puts back a message it removed. `/api/queue/edit`, `/api/queue/remove` and `/api/queue/send` take the chat and the message's `id`.
Send now moves that item first, interrupts generation and waits for active tools to settle.
Prioritizing a steer in a different browser keeps it bound to the session that issued it.
The server keeps that binding in memory only. After a restart, **Send now** authorizes
only the selected message using the current browser session. A chat
holds at most 20 queued messages and a profile 40. `GET /api/chat` returns the chat's queue
(`queue: {items, held}`). A new chat is not saved until its first reply ends, so one whose
first messages only wait for a run elsewhere is listed by `/api/me` and `/api/chats` all the
same, first, with `waiting`, how many messages wait, and a title from its first words; it
goes from the list with its last message, or when it is deleted. A new chat whose first reply
still runs is listed first too, with `running`, so a reload keeps it. While a run goes on, each
change reaches the pages following it as a `queue` event. When a run ends with `done` or **Stop**, the server starts the chat's next message,
or else the one that has waited longest in another chat. Steers the request never read or refused
go to the front of its chat's queue. After an error the queue is held (`held`), the failed message
first again, until **Send now** or a new message there. Nothing starts after a sign-out, a revoked
profile or a restart. Signing out drops what that browser session queued, the words its runs never
read, and messages kept over a restart, which records no session; revoking a profile deletes its
queue file. A page following a chat whose queue is about to send waits up to five seconds for that
run. Deleting a chat deletes its queue. A queued command has `kind: "compact"`.

An `error` event has a `reference`, the first eight characters of the request's ID, which the page
shows behind the message. `jarvisctl logs --request <reference>` shows what every program did for
that request, without its words.
Entries without a kind are messages, including text beginning with a slash.
Set `identified: true` on a steer to receive its ID and a `steers` event.
A chat detail response lists unread steers. The same edit, remove and send routes
accept a steer ID until Jarvis takes it. A stale mutation returns HTTP 404. If the turn ends first, the same ID
identifies the queued message. Manual compaction reports counts or a reason and
keeps the summary private on the server.
The server rechecks the account limit and the original browser session before dispatch.
After a restart, resend entries whose browser session can no longer be verified.

The meter and the plan reach the page as events while the run works: `context` (`used`, `window`,
`estimated`) after every model call and, as an estimate, after every tool result; `compacted`
(`before`, `after`) for work or conversation compaction. The event marks estimates
and distinguishes a trim from a summary. The page also receives the todo list,
which is also saved with the reply. The engine sends a heartbeat every 10 seconds; one that is
silent for 60 seconds is ended. Every line it writes is checked: known keys, bounded sizes
and types, and what does not pass is dropped.

A request remembers what earlier requests in its chat did, not only what they said. Each engine
starts afresh, so its last line also carries the turn the agent kept of the request (its tool
calls and the results and pages they returned, up to 256 KiB; a larger one is kept without them).
The server keeps it with the reply (`turn_memory`, removed with the reply or the chat, never sent
to the page) and gives the newest back with the next request, up to 4 MiB of one turn and 24 MiB
in all. What is longer first loses the work that its own summary covers. The engine
reads each as a saved conversation's turn, in the words the chat shows, and marks it outside or
private whenever its work holds such text. A follow-up therefore answers from a page an earlier
request read instead of searching and reading it again; the remembered conversation's room
(`[chat] memory_tokens`) is made by summarizing first: the older requests with what their tools returned, then
the newest one's own work. Only when that fails, or is not enough, is the oldest work left out, as everywhere.

The server sets a single deadline using the longest of `[chat]`’s
`max_seconds` and `thorough_seconds` and `[coding.chat]`’s `max_seconds`, plus
two minutes for cleanup. Time, step and call limits left at their chat defaults get long-task ones. The profile cannot change the server’s limits.

### Restarts

On SIGTERM the service takes no new request (it says "Jarvis is restarting. Try again in a
moment."), keeps each running run's latest checkpoint and event file, ends its engine without
telling the page the run stopped, and exits. The engine checkpoints after each step
and at compaction. The next one goes on from the checkpoint. It keeps the steering order, outside sources,
elapsed time and used calls. If an action may have run after the checkpoint or there
is none to go on from, the reply reports an interruption. Jarvis leaves the workspace in place for
inspection. A stopped run stays stopped. Queued messages and added words stay in the queue's file until the run's own
file has them, so a crash loses none. A run cut three times or a removed profile ends
recovery. The service keeps a private copy of attached images during recovery
and removes it when the run ends. Earlier steps and restart notes stay with
the answer. Unfinished attempts appear as unconfirmed. Event numbers continue
across restarts even when the journal reaches its size limit.

The page follows a request by chat, request ID and event number. If the run
finished while disconnected, the server returns its saved answer, including
the saved portion of a stopped reply. Following
a run never repeats its work. Playback also uses the request ID so an older
reply leaving the chat cannot change which answer plays.

**Delete chat** in **Chat actions** removes a chat from the profile's list after confirmation while
no reply runs. The chat can't be opened again; its transcript moves under `transcripts/deleted/`
so the record stays on disk (as the terms of use say) without Jarvis indexing or recalling it. The
page names the signed-in person as Owner or Tester under their name.

**Play** under a reply speaks it in the profile's chosen voice (Kokoro or
BlueTTS v3, switching to the configured fallback voice or a gender-matched installed model when
a reply's language requires it). Speech uses only accepted text. While a tool or correction can still change the answer,
the page shows activity. The tool-free preview can show plain text early.
A stopped reply and a reconnect keep only accepted words and activity.
The server replaces legacy drafts and unmarked text with progress before sending
them to subscribers or writing the run log. Replaying an older log uses the same rule.
Jarvis saves each spoken reply with its chat. **Play** starts at once either way: a kept reply plays whole
(in a media element, which a phone keeps playing with its screen locked), and a reply still being
spoken plays the sentences spoken so far, then each as it is spoken, without speaking anything
twice; speaking runs many times faster than playing, so playback never waits after the first
sentence. A reply played in another voice is spoken and played sentence by sentence the same way.
Speech goes to the page as Ogg Opus at 32 kbit/s, about a twentieth of the WAV, when the browser
plays and decodes Opus (the page checks once, with a 20 ms clip) and FFmpeg is installed; otherwise
as WAV. As base64 WAV, BlueTTS speech is about 115 KB a second, enough to outrun a slow connection
and hold the reply's text back behind it. A reply played once stays in the page (the last 12), so
**Play** on it again starts at once. If a phone drops the connection while the audio arrives, the
page asks once more for the rest. With **Speak replies** on, the sentences also
play aloud over Web Audio as they are made. Either way the reply is over as soon as its text
is done: the message box is free and the model takes the next request while the speech finishes.
A reply that starts over (a later step's answer, or one given again for words steered into it)
is spoken from its start, and only the answer that stands is kept for **Play**. Installed TTS models are pre-warmed in the background
at startup so the first spoken reply avoids cold ONNX load delays. They are loaded in
the speech service ([ADR 0069](adr/0069-one-speech-process.md)), which the server keeps running for as long as it runs itself, however it was started. Each kind of speech runs one
request at a time. A reply played after the profile's voice changed is spoken anew in the new
voice and kept too, beside the earlier voice's recording. While Jarvis works before replying, live tool steps and progress appear inline above
the reply and collapse into a step summary once the answer begins.

## Speak

**Dictate** (the microphone) adds speech to the message box for up to five minutes. With a speech server set
([speech-server.md](speech-server.md)) the words appear while you speak, after what the box already held, and a
later pass may still correct them. Editing meanwhile keeps your edit: only words said after it are added. Select
the button again to finish, or send: the message goes once its last words are in. Without a speech server, the
words appear once, when you finish, from Voxtype with the voice's own settings (voxtype-web.toml in Jarvis's
config folder). A server that does not answer gives no words, and the page says speech is unavailable. With
`audio.clean_speech` the noise
behind your speech is turned down for the words that stay, not for those shown while you speak, so the last pass may
correct some. The page asks the browser not to remove noise itself
([measurements](models.md#turning-noise-down-first)). If the connection breaks, the page uploads the recording it
holds.

While you talk to the page, with the button or after the wake word, Jarvis is silent: a reply being spoken stops
and does not resume, and a reply that becomes ready waits. If you said something, the waiting reply is not spoken
(**Play** under it still works); if you said nothing or cancelled, it starts then.

**Start voice** (the waveform) turns on hands-free listening ([ADR 0058](adr/0058-webchat-live-speech.md)), remembered
in that browser and off until you turn it on:

- With hands-free listening enabled, Silero detects speech locally. **Speech can leave the
  device before the wake word.** The browser sends bursts including a short lead-in and trailing
  audio over `/api/wake-listen`. The server discards unmatched bursts in memory and transcribes
  a match on the same connection. `/api/wake` exposes phrases and availability. Only the public
  detector is downloadable at `/api/vad/model`. The private wake models stay on the server.
- The CLI uses its device token on `/gateway/v1/wake-listen`, `/gateway/v1/listen` and
  `/gateway/v1/speech`. The client reads the first ready message even when it arrives with
  the WebSocket handshake. Its Spotify commands use the same profile grant as Jarvis Web.

- After the wake word, two short tones say it was heard. Say the request; it is
  sent when you stop talking. **Cancel** or Esc drops it. If the connection fails meanwhile, the page says so.
- Its reply is always spoken, also with **Speak replies** off, as is the reply to a message you dictate while the
  page listens.
- It goes to the open chat, or starts a new one when none is open. While a reply runs, it is added to it or
  queued, as your setting for sending during a reply says. The answer to words added this way is spoken, also when
  they stopped the reply's speech. What is in the message box stays there.
- Only the microphone is used, and the page refuses an input that is the computer's own sound. What the speakers
  play still reaches a microphone in the same room, so the page asks the browser to take it out. Chrome and Edge
  on Windows and macOS take out everything the computer plays. Firefox, and any browser on Linux, take out only
  what they play themselves; Firefox only what goes through Web Audio, so while it listens the page plays every
  reply that way.
- One tab of a browser listens: the one you last turned to. A page must be open and, on a phone, visible; the
  page keeps the phone's screen on.
- Leave it off on a PC where the desktop Jarvis listens too: both would answer.

Measured 2026-12-10 with ten one-minute readings sent at speaking pace to the [speech server](speech-server.md) as
set up there, without noise turned down: new words came every 0.87 s (1.4 s at p90). Dictation stopped a second after
the last word gave its final text 0.06 s later (0.76 s at p90), and stopped in the middle of speech 1.4 s later (2.1 s
at p90). With noise turned down, measured 2026-12-11 on twelve readings of 3 to 13 s, a dictation's final text came
0.9 s later than without (median) and a request's after the wake word 0.2 s later.

## Images

When the model can read pictures, testers can attach images to a message (the attach button,
paste, drag and drop, or /image): PNG, JPEG, WebP, GIF or BMP, up to 10 MB and 24 million pixels
each, and up to 4 per message. Thumbnails stay in the browser until you send the message.
Select **×** on a thumbnail to remove it. When you send, Web uploads the images
before it interrupts a reply in this chat. If the upload fails, the reply continues and
your draft stays in the box. During an upload, **Undo** cancels it and keeps the draft.
Images and text go together as a new message. A process of its own, without files, network or much memory, decodes
each one and saves it again as PNG or JPEG
from its pixels alone, which drops its metadata, comments and colour profile. That copy waits in
uploads/<profile>/ in the state directory, beside the profile's chats, until its message is
sent. Then it is removed from there and goes to the turn. A profile can have up to 16 images
waiting (64 MB at most; the oldest go first). One not sent within a day can't be sent any more:
it is deleted at the next upload or send of any profile, or when the service starts. A profile
can send 20 uploads in ten minutes, and one at a time; an upload has 15 seconds plus a second
for every 128 KB to arrive. The whole service decodes two images at once. When a message can't
be sent, the page puts its images back on it; once the server has taken them for a reply that
then fails or is stopped, the page asks for them again.

Jarvis distinguishes a tester's browser workspace from the operator's computer and files.
The signed-in profile determines how replies address the user; it does not change tool permissions.

## Attachments, questions and settings

Any other file goes to the workspace: attach it with the button, paste it or drop it on the message box, up to 10 files
of 50 MB each. So does a picture that the model cannot see or that is one too many. A file goes up at once, in its
turn, and shows its progress; **×** cancels it or takes it off the message, and **Try again** sends one that did not get
through. Send waits for the last one. The files wait in the workspace's hidden `.uploads` folder, for a day at most,
30 per profile. With the message they move to `attachments/`, under their own names, and the message names each path in
a line below the words. In the chat, that line is a button that opens the file in Files.

Jarvis goes by what a file holds, not by its name. Programs, installers, app packages, disk images, 7z and RAR archives,
archives with a password and Office files with macros are refused, and the page says why. Programs in a zip or tar
archive are left out, and the page names them. Source code and scripts are kept
([ADR 0093](adr/0093-files-are-looked-at-before-they-are-kept.md)).

When a request begins, the server saves a checked copy of each picture under
`attachments/` in that profile’s Files. These copies use generated names and
remain until removed from Files, even if you delete the chat. Python commands
can import Pillow to edit a copy or save an animated GIF. The original chat
picture follows the transcript retention rules.

When Jarvis asks you to choose, the first option is recommended and preselected.
Pick another option or type your own answer below the choices. **Send answer**
submits the group. You can also reply in the composer.

Ask for a display, accessibility, chat, voice or personality setting. Jarvis can
show the value or propose a replacement or reset. Review the value and choose
**Apply change** to save it. Browser preferences stay in that browser. Voice and
personality changes use your signed-in profile. Effort belongs to the current chat.
These controls do not grant permission to publish, connect accounts or administer
another profile. Asked about itself, Jarvis shares only what Diagnostics shows: its
name, version and context window. Its instructions, its tools and the gateway leave out which model answers
and what software serves it, and it says so when someone asks.

## Following a reply

A new chat greets you according to the local time on your device. On taller screens, you can resume a recent chat
or open a shortcut. The shortcuts depend on the features available to your profile.

Sending a prompt moves the conversation to the newest message and follows the reply as it grows.
Scroll up to pause; choose **Resume scrolling** or return to the bottom to follow again. The
composer shows the context meter at the right on desktop after a chat starts. Open it
to see tokens used and remaining, total capacity and the number of exchanges.
Below the reply, the copy and playback row lines up with the reply. The same line shows when Jarvis
finished and the measured speed in tokens per second. Today’s replies show the time without
a date and include the total recorded thinking time, for example `9:20 PM · 91.2 TPS · Thought for 2.1s`.
The buttons and timing stay on one line. On narrow screens, scroll the timing details sideways. Long thinking times include hours, for example `1h 2m 3s`. Hover over the time for the full date and elapsed time. Saved replies show only the figures
recorded for that reply.
Your prompts appear in blue bubbles on the right. Replies are plain text across the page, and screen readers
name who speaks.
Each message you sent ends with when you sent it (`6:45 AM` today, `Yesterday 6:45 AM`, then the
date; hover for the full date) and its own copy button, at the bubble's bottom right. Messages
saved before send times were kept show only the button. The thinking, timing and **Stopped** marks read in the
reply's language (Hebrew, Arabic, Spanish, French, German, Italian, Portuguese, Russian, Hindi,
Japanese, Chinese and Korean, else English), with durations in that language's units, spelled out
in Hebrew and Arabic; until the
reply has words of its own, the request's language stands in. In Hebrew and Arabic those lines
run right to left, while the buttons keep their places. In Hebrew and Arabic text, a number and its unit
(`35 °C`), a signed number and a file's ending keep their left-to-right order. Streaming shows accepted text
as it arrives. Blocks waits for each paragraph, list, or code block to finish. Both modes handle a response delivered in one network chunk.

### Steer, queue and effort

While Jarvis replies, **Send** or Enter interrupts the reply in this chat and starts your
new message ahead of anything waiting. An active tool finishes stopping first. This works
with text, pictures or both. For hands-free speech, **Steer** adds your words to the running
request at the next step. If the answer is already appearing, those words go first in the queue.
**Queue** (Ctrl+Enter, or Cmd+Enter on a Mac) holds a message until the reply's text is done;
queued messages are sent one at a time, in order, and with **Speak replies** on each one's reply is
heard after the reply before it. **Send now** interrupts generation and puts only the
selected message first. An active tool settles before that message starts. Web runs shell
commands in the foreground because even a read-only shell sees live files and shares the
lifetime of its turn. Other messages and your draft stay in place. Edit or remove a waiting
message in its row. Up in an empty box edits the last one. Steered words wait first in the
queue if the reply ended before it read them, or if the server could not hand them to it. Words
steered when no reply runs are sent as a new message, or, while the page still waits for its reply
to end, go back to the box with `Jarvis is finishing its reply. Your message is back in the box.` A command (`/new`, `/theme`) typed
while Jarvis replies is for the page, not for Jarvis, so it runs at once. Esc stops the reply from
anywhere on the page, unless a dialog, a menu or another text field has focus and keeps its own
Esc. While a reply runs, the empty box shows **Stop**. Type a message or attach a picture
and the same button becomes **Send**. Esc stops a reply without clearing a draft. On a phone,
tap the waiting count to manage messages. Open **Chat options** to change thinking effort. While Jarvis works in another chat,
nothing can join its reply. The Enter hint says **Queue**.

The queue belongs to the server, not to the page: it is the same after a reload, in another tab and
on another device, and each message is sent when the reply before it ends, even when the chat is not
open. When a reply ends, the page follows the run the server starts next, and with **Speak
replies** on its speech is heard after the reply before it. Stop keeps the queue going, as in Claude
Code.

The queue is headed **Your next messages** and says when they send: `Sends when Jarvis finishes`,
with the working time added once a run has gone on for a minute (`Sends when Jarvis finishes,
working 42 min`). Steers say **Joins at the next step**. You can edit, remove or prioritize a steer until Jarvis takes it. The working line
about waiting for the model uses other words, so the two are never mixed up.

A queued message is edited in its row: the pencil, or ↑ in an empty box for the last one, turns the
row into a text field. Enter saves it where it is, so the order never changes, Shift+Enter makes a
line, and Esc cancels without stopping the reply. Leaving the field saves what was typed (an empty
or unchanged field goes back to the message). A long message shows two lines, and all of it on
hover. Below 480 px of width the row's buttons take a line of their own, and on a touch screen they
are at least 44 px high. After **Remove** or **Send now**, focus goes to the same button of the
next row, else the previous one, else the message box. **Remove** shows `Removed: …` with **Undo** in
the line above the box for six seconds (longer while the pointer or focus is on it), which puts the
message back at its place; changing chat or doing something else clears it. A hidden status line
says what changed (`Queued: …. 2 waiting.`, `Removed.`, `Sent now.`, `Message 2 edited.`). A chat
that only holds a queue shows in the sidebar with the number waiting and opens to its queue. It
cannot be renamed and takes its first words as its title, the same before and after a reload. When the server starts a waiting message the status line says `Sending: …. 1 waiting.`, and
a change that moves a message to the front says `Moved to next.` The other chat's title
in the `Jarvis is working in` line is cut with an ellipsis, whole on hover.

When the browser cannot reach the server, a failed action says what is left: a stop says `Could not
stop the reply. It is still running: press Stop again.`; a message that could not be queued or
steered says `Jarvis is under maintenance. Your message is still in the box.` and stays there; a change to the
waiting messages says `Jarvis is under maintenance. Your waiting messages are unchanged.` Only when the browser itself
knows of no network does it say `You’re offline.` instead. A reply the connection
cut off says `The connection to Jarvis was lost. Try again.` `Jarvis is temporarily under
maintenance` shows when the server answered that it was down. Focus stays in the message box when
the first message of a new chat, or the last waiting message of a queue-only chat, turns the page
from the empty chat into the conversation.

After a reply failed, the queue is paused: it says `Paused: the last reply failed` in the warning
colour and each message has **Send now**, which sends it and lets the rest go on behind it. A
queued message whose reply failed is first in the paused queue again. A message you sent yourself
whose reply failed before it made anything returns to the box if it is empty. If you have already
typed a draft, the unsent request appears separately. **Undo** after removing the only message of a paused queue puts it back paused.

### A run that goes on

A run belongs to its chat on the server, not to the page. Closing the tab, a phone going to
sleep or a lost connection does not stop it: the page asks for the run again from the last event
it has (`POST /api/run/follow`, each event carries a `seq`), waits longer between tries while the
server cannot be reached, and shows no error. Opening a chat whose run is still going shows the
working line with its time (`Working, 42 min`) and follows it the same way. **Stop** still works
while following. A reply you stop stays on the page with its steps, in its chat, and is marked **Stopped**
under it, also when the chat is opened again; one stopped before it made anything is not kept, unless you sent
another message in its place: then yours stays in the chat, marked **Stopped**. If the box and queue are
empty, its words return to the box and the line above it says `Stopped before Jarvis wrote anything. Your
message is back in the box.` A stop starts the chat's next queued message, or else another chat's, and the
line above the box says so: `Stopped. Sending your next message.` or `Stopped. Jarvis is now working in <chat
title>.`; when the message that starts is in the chat you have open it says `Sending your next message.`
instead. A stop with nothing to start clears an earlier `Sending your next message.` instead of leaving it. A
steer the reply could not take (its answer had begun, or it was ending) says `Jarvis is finishing its reply.
Your message goes next.`
**Stop** from a tab or after a reload that did not
start the run says `Nothing was running.` if the run had already ended. The page then asks the server
which run is going, so the other chat's timer stops. When a run ends while the tab is
hidden, the tab's title says so (`Done · Jarvis Chat`).

The working line says what is waited for. A request that has had no model turn yet reads
`Waiting for the model: Jarvis is finishing a step for someone else`, and adds `N requests
ahead, each waits one step` only when more than one is ahead. Between its own calls a run
may wait for the model while another profile's request has a turn; the line adds `(model busy, a
moment)` only if that lasts more than a few seconds, and drops it by itself.

Jarvis works in one chat of a profile at a time. In another chat of the same profile, a line
says `Jarvis is working in <chat title>, 42 min`, with a link to that chat and **Stop**; the time
counts every second for the first minute and every 15 seconds after. What
you type there waits in that chat's queue (`Sends when Jarvis finishes in <chat title>`), kept by the
server, which sends it when the run ends; in a new chat that is a new chat made for it. The server's
`busy_chat` refusal is handled the same way.

The context meter (below the composer, in chat options and via `/context`) moves while a model call
writes, from the last figure the server reported plus the tokens streamed so far, at most once a
second. It always shows one figure. A chat opened again shows the figure its last request
reported, including whether it was an estimate. The server saves that figure (`context` in `GET /api/chat`); a chat saved
before that was kept shows a guess from its words, marked `~`. Users can also run `/compact [focus]`
(`POST /api/chats/compact`) between replies to fold the conversation, and what its tools returned, into a structured summary
(keeping an earlier request's open tasks and the touched files in the prompt) without removing visible turns from the chat.
The newest exchanges stay word for word while they take under 30% of the window. A longer one is summarized as well.
The engine writes it, as in the terminal client: the same code and the same notes, asked for or automatic. Words after
`/compact` come before its usual rules. A summary lists what you asked for, decisions, files, errors, open tasks, where the
work stopped and the next step. Notes without those headings are asked for again, and then the chat stays as it was.
With each chat the server also keeps the files Jarvis wrote, how the model counts its tokens, and which history could not
be summarized, so that not every request tries it again.
You can also choose **Compact** in **Context window**. On a phone, open **Chat options** to find it.
During a reply, Enter queues the command. Ctrl+Enter (Cmd+Enter on a Mac) or **Interrupt and compact**
in the context panel stops the reply and compacts first. The page reports the outcome without
displaying the private summary. Jarvis can still compact automatically.
Set `auto_compact_percent` in `[chat]` to an integer from 1 to 100 (default 80).
Web tries to summarize older work around 80% of the context window, or earlier to
reserve room for the answer. It keeps the current request, corrections, file references
and recent tool exchanges. Each summary is written from the request, what was added since, the exchange
before it and the work, so a short "yes, do that" keeps its meaning. A look-up whose result was summarized
or cleared may be made once more; an action never is. It budgets the recent exchanges against a 30% target.
Required instructions, conversation history and the latest exchange can exceed it.
If the summary fails, Jarvis keeps the existing context while it fits and
trims only as needed.

When a long run clears old tool outputs to make room, Jarvis saves them in the workspace's
`.tmp/tool-results/` folder (exposed read-only to `read_file` at `/tmp/tool-results/` via
`<persisted-output>`). When it compacts the run's context, the meter drops to the new size and the
step log adds one line, such as `Compacted 118k to 22k tokens`. A run that was cut by a restart and
picked up again adds a line saying so.

The chat's newest todo list stays pinned above the message box, in view wherever you scroll, and
leaves once it is finished and you send another message. Folded, it is one line: what Jarvis is doing
(`Running the tests`), a ring and a count (`2 of 5`). Open, each finished task has a check and the
one being done a filled dot. It starts open while a reply runs in a window with room for it, and folded on a phone;
once you fold or open it, it stays that way until you reload the page. When a run ends with tasks left, the line names the next one
(`Unfinished: Run the tests`). Reopening a chat shows the list the run left.
A long run's step log keeps its newest 30 steps in view and folds older ones into groups
(`40 earlier steps`) that open on a click, so hundreds of steps stay fast.

For a single-line draft, the desktop effort button below the message box shows the level as three bars and its name (Med for
Medium). It opens a small panel with a slider for the chat's **thinking effort**: **None**, **Low**,
**Medium** or **High**, its track lit in segments up to the level like the button's bars, and under
it one line on what the current level does. Drag the slider or click a level's name; from the
keyboard, open the panel with Enter, Space, Up or Down, set the level with the arrow keys, Home or
End, and close it with Enter, Escape or Tab; a click on the button closes it too. On a phone, choose the level directly in **Chat options**. It sets how hard Jarvis thinks at the start of each request in that chat, as
`client.effort` does in the terminal, and Jarvis may still think harder on a hard request. Each chat keeps its own effort,
including one chosen while a reply runs; a new chat starts at **High** (see
[Thinking in the web chat](models.md#thinking-in-the-web-chat)). The model has the same budgets as in the terminal client,
read from the same keys of the server's settings: at **High** a step may think for the most of `chat.thinking_raised_tokens`,
`coding.chat.thinking_raised_tokens` and `coding.reasoning_budget_tokens` (8,192 tokens as they ship), a reply may take `coding.chat.reply_tokens`, a tool result 20,000 characters, and earlier
exchanges may take most of the context unless `chat.memory_tokens` says less. The chat shows the latest 100 exchanges. It loads the
eight most recent activity logs when opened. Choose **Show earlier steps** on
an older reply to fetch its log. Earlier exchanges may remain in model context
as a summary or short excerpts. These are lossy. The separate transcript
archive has its own retention settings.

### What Jarvis did

Above the reply, each step Jarvis took is one line, in order, as a coding agent's log shows it:
the tool's name and what it was called with, such as `Fetch(docs.python.org/3/whatsnew/3.14.html)`,
the seconds it took, and a result line under it. A dot gives the outcome: green done, red failed,
amber not run or not confirmed, grey and blinking while it runs. A command shows the first lines
of its output and how many more there are. The line above the message box shows the current phase,
elapsed time and tool count. Thinking time stays below the reply until the local day changes.
Open a group of successful file reads to inspect its individual results. A failure or uncertain
outcome gets its own line. The chat displays only accepted answer text, never a provisional draft. When Jarvis can't answer because of the service
(the model is down, or the page can't reach it), it says it is temporarily under maintenance and
to try again later.

Open a step to see every argument and the whole result, with line numbers. A long result scrolls
inside its own box; **Copy** copies either. Each string is cut at a set length with a note saying
how much was left out, and whatever would show how the service is set up is masked: secrets, home
folders, Jarvis's own folders and keys, and internal addresses. The workspace stays as it is
([ADR 0049](adr/0049-webchat-shows-steps-in-full.md)).
Reopening a chat restores the steps of completed replies; older replies keep the shorter rows they
were saved with. A long run keeps its whole log: it is bounded by size, not by a count of steps,
so the oldest steps give up their arguments and results first and keep their lines, which the
page folds. A missing result never counts as a success.

### Image result links, charts, diagrams and math

When Jarvis shows a search image or takes a `browser_screenshot`, it appears in a responsive gallery under the reply. Click to
enlarge it in the lightbox (with its caption, zoom toggle, download button, and arrow-key
navigation when several images appear), and use Escape or click outside to close it. If the
primary image host times out or refuses the request, `show_image` falls back to the search
result's thumbnail URL before failing. It uses the normal web checks, and the server
re-encodes the picture before serving it to that signed-in profile. The chat keeps up to four
images per reply, 512 KiB each, and the latest 24 per profile. Deleting a chat removes its shown
images from the chat, not the tool record in its transcript.

A listed image result links to its specific source page when the search returned one. If it
only returned a homepage or no source page, Jarvis links to the picture itself. The browser
never fetches remote images from Markdown; a Markdown image reference renders as a safe link chip
instead.

Replies render rich visuals natively in React and SVG with zero raw HTML or inline script
injection. The browser chat's instructions (`contracts/prompts/chat-web.md`) tell the model which
blocks the chat draws, and the local preview (`--local`) gets the same instructions:

- **Charts** (`chart` fenced JSON blocks): interactive bar, horizontal bar, line, area, donut, and
  scatter plots with hover/keyboard tooltips, a tabular **Data** view with CSV copy, **Source**
  view, lightbox expansion, and PNG/SVG export.
- **Diagrams** (`mermaid` fenced blocks): vector flowcharts, sequence diagrams, state diagrams,
  pie charts, and timelines with **Diagram/Source** tabs, lightbox expansion, and PNG/SVG export.
  A report draws flowcharts and sequence diagrams itself (`host-rs/reports/src/diagram/`), since it runs no
  script but its own: the text stands below the drawing, and what cannot be drawn whole stays text.
  Text trees and sketches (`ascii`, `diagram`, `tree`, or box-drawing blocks) render in a tight
  left-to-right monospaced frame without line numbers or wrapping.
- **Math**: inline (`$...$`, `\(...\)`) and display (`$$...$$`, `\[...\]`) LaTeX is typeset by
  KaTeX (MIT), with a **LaTeX** copy button. Its script loads the first time a reply holds math;
  until then the formula shows as its source. A dollar amount such as `$5` or `$50k-$80k` stays
  text.
- **Lyrics and poems** (`lyrics` or `poem` fenced blocks, with the title after the block's name):
  a lyric sheet in the reply's typeface, with each section's name as a small label, the chorus
  marked by a rule at its start, sung asides in parentheses muted, and a **Copy** button. Lyrics
  written as Markdown, with section names alone on their lines in square brackets or bold, get the
  same card.
- **Prose**: replies are parsed as CommonMark with GitHub's tables and strikethrough (markdown-it,
  MIT), so a list item keeps its code blocks, paragraphs and nested lists. Footnotes, `<sub>`,
  `<sup>`, `<u>`, `<mark>`, `<kbd>`, `<br>` and collapsible `<details>` sections render; any other
  HTML shows as text. Replies also support inline hex color swatches, titled links,
  `<https://...>` autolinks, fenced code inside blockquotes and callouts, and unit-aware sortable
  tables. Links appear in the **Sources** bar, without image links or a second link to the same
  site. In a right-to-left reply, lists, tables and callouts run right to left.

## Conversation titles

A new chat gets a short title based on its first question and reply. Jarvis names it in the
background, after delivering the reply, in the language of the question. If the model is busy,
cannot return a title, or writes it in a script the question doesn't use, the chat keeps its
initial first-message label. Open **Chat actions** beside a saved chat and choose **Rename chat**.
With the chat link in focus, Shift+F10 opens the same actions. Your title takes precedence even if Jarvis is still generating one.

## Persona, voices and display

The default Web personality describes how Jarvis helps with research, writing, code and sites
in the signed-in workspace. Desktop settings are separate.
**Settings → Personality** lets each tester say how Jarvis talks to them (up to 4,000 characters).
Closing Settings with an unsaved personality asks first. The **Speech** page lists the
curated local Kokoro (American and British English) and BlueTTS v3 (Hebrew and English) voices
with model and gender filters, instant pre-generated MP3 previews (`/voice-demos/<id>.mp3`,
defaulting to `kokoro:af_heart`), and separate primary and language-fallback voice slots. Jarvis's
name stays fixed. The personality is given to the model as the tester's description of how Jarvis
comes across, below every other rule, never as what it is. Earlier replies in a chat are sent back
as history; the model is told that replies made under an earlier personality don't bind it, so a
chat carries on under the current settings.

The sidebar lists the pages above your recent chats: **Memories** and **Speech** on every profile,
**Files** and **Sites** with a workspace, **Whitelist** and **Usage** for the owner, and **CLI & ACP** on a computer when
the site offers the client. Find
**Artifacts** inside **Files**. Below 1024 pixels wide the sidebar is closed and the menu button, at the top
left of every page, opens it. On a desktop, **Hide sidebar** beside the name closes it, and the browser remembers that. Your name
at the foot of the sidebar opens **Settings**, where **Account** has your sign-in methods, Spotify, signed-in computers
and **Sign out**. In **Speech**, turn on **Speak replies** for this device.
Switching views keeps unsaved voice choices. The old `?view=voices` address still works.

Back, Forward and reload restore the current destination. A new chat has its address from its first
message on. File and artifact paths appear in the URL fragment. A copied address includes that path and still requires access to
the workspace. Memory searches and draft text stay out of the URL.

Each chat keeps its unsent text and images while you switch conversations in the same
tab. A new chat has a separate draft. **Ask Jarvis** adds the file’s workspace path to your draft.
Long conversations show recent turns first and fill in earlier turns as the browser
has time.

Charts support tap-to-inspect tooltips and
stacked legends on narrow viewports, while tables and diagrams scroll horizontally without
breaking cell text.

**Settings → Appearance** has the theme (System, Light, Dark), text size, higher contrast, reduced
motion, wider line spacing in replies and always-underlined links. **Settings → Chat** has how replies
appear (**Streamed** word by word or **Blocks** a section at a time, also `/display`), what speaking during
a reply does (**Steer** joins the reply, the default, or **Queue** waits for it), **Time Format** for the times on the
page (`4:54 PM` by default, or `16:54`) and opt-in notifications for replies that finish in a background tab.
Both sections are saved to the account with `POST /api/preferences` and come back with `/api/me` and the
status check, so every browser shows the same choices and an open page picks up a change within about 15 seconds.
A change made while the server cannot be reached is sent once it answers. Each browser still asks for its own permission to notify, and hands-free listening
stays with the browser it was turned on in. While a prompt runs, the
browser tab title and favicon update to show progress and mark unread replies. The message field follows the direction of your text.
When a draft wraps, it fills the width above the buttons. Select the name and effort level below a wrapped draft, such as **Jarvis High**, to open **Chat options**. The **+** button on the left attaches
files. The attachment and voice controls stay visible when available.
You can attach files and dictate while Jarvis replies.
A draft or attachment shows **Send**. Clearing the box shows
**Stop** if Jarvis is working and neither button otherwise. Press Enter or the Send key on the phone keyboard to send a message.
Shift+Enter inserts a new line.

If Jarvis can't be reached when you open the page, you get the maintenance screen until the connection returns. A chat
that cannot be loaded stays open with what was already shown of it, takes no messages, and loads by itself when the
connection returns. Opening a chat again goes back to where you were reading, unless it has new messages or the page was
reloaded.
Files, Sites, Memories, Whitelist and Usage load again when you return to the tab after 15 seconds or
more, so changes made on another computer show without a refresh button.
A page you open again shows its last contents at once, then updates them. These are kept only in the open
tab, and cleared on reload, sign-out or account change.

A refresh draws the sidebar, the page's name and any search box before the server answers, with placeholders
for the rest. For this the browser keeps which pages and buttons the account has, how many chats it had and
how many rows each list showed (`jarvis.shape` in local storage). It holds no names, titles or text, and
signing out clears it.

When a newer version of the page is published, a notice at the top of the page says **A new version is
ready.** without moving the page. **Reload** loads it and puts back the message you were writing,
attached images included; the cross dismisses the notice until the next reload.

The browser UI source lives in `webchat-ui/` (React, TypeScript, Tailwind CSS, Vite, managed
with Bun) and builds into `packages/jarvis-host/src/jarvis_host/webchat/ui/` via `bun run --cwd webchat-ui build`.

**Settings → Diagnostics** opens with **Core**, the services behind Jarvis Web: the page itself, the AI model, web
search, speech to text, spoken replies and the wake word. Each is **Available** (green), **Degraded**
(yellow) or **Unavailable** (red). The model is degraded while it loads or requests wait in line for it, and speech
to text is unavailable while the speech server is off. Jarvis checks the search and speech servers at
most every 15 seconds, without searching or transcribing anything. Below it, **Server hardware** shows as bars how busy the PC's processor
and graphics card are and how much memory and video memory are in use (blue, amber from 70%, red from 90%). Then come
the version, the terms of use and what is recorded. The page and its API name no
AI or speech model, address, path, key or other profile.

## Rename or edit a workspace file

In **Files**, open a regular text file (up to 128 KB) and choose **Edit** to change its text
directly in the browser (`Ctrl+S` or **Save**). Saves check the file's revision so a concurrent
change is never overwritten, refuse symlinks, hardlinks and null bytes, and write atomically.

Tab and Shift+Tab leave the editor. Switching views keeps unsaved changes in the tab,
including after a failed save. Save or discard edits before reloading the page.

On narrow screens, open **More file actions** for copying, downloading and renaming.
Choose **Rename** to rename a file in the same folder without replacing another entry. The server
normalizes Unicode and refuses hidden names, path separators and control characters. Wait for the
profile's current reply to finish before editing or renaming.

## Memories

**Memories** lists the long-term memories Jarvis keeps for the profile (ADR 0040), newest first,
fifty at a time, or those that share a word with a search. Each shows what it is found by and
when it was saved and recalled; one saved while outside text (a page, a file, a command's
output) was in the request says so. Forget one with its bin, or tick several and choose
**Forget selected**. A memory is forgotten only as it was listed: one corrected since is kept
and the page says so. Forgetting wipes the words from the profile's memory file; the audit
log records only the numbers forgotten.

Above the memories, **Instructions** lists saved instructions filtered by the same search.
Jarvis changes them only when directly asked for a standing instruction for future chats,
not in response to a correction or a direction for this chat. The saved note uses the user’s
own words. A chat request to remove or replace one must explicitly name its number;
a request to replace it must also give the new text. Forget one with its bin;
it is forgotten only while its number still holds the words the page listed, and the audit
log records only its number.

## Delete several chats

Choose **Select** beside **Recent chats**, tick the chats, then **Delete**. As with one chat,
they leave the list and their transcripts stay, as the terms say. Wait for the profile's
current reply to finish first.

## What is recorded

Each profile keeps its records below profiles/<profile>/state/jarvis/ in the state directory,
in the desktop Jarvis layout:

- transcripts/<session>.jsonl: one transcript for each chat, in the same format as the desktop
  transcripts (ADR 0036): each request, the model's steps, tool results and the reply;
- transcripts/pictures/: each image attached to a message, once, for as long as its transcript
  is kept;
- speech/<session>/: the chat's spoken requests (<time>-request.wav, with what was heard
  in the transcript) and spoken replies (reply-<hash>.wav, one per reply and voice, kept as the
  reply streams or when it is first played in another voice);
- speech/pending/: recordings from the page turned into text but not sent yet, capped at 16 per
  profile and deleted within about 30 hours (after a day, at the next six-hourly tidy-up). A recording from a
  signed-in computer is never kept.

Recordings and transcripts are never deleted for being old. A chat none of whose files changed for
seven days is compressed (`host-rs/web/src/sweep.rs`, a few minutes after the service starts and every
six hours): its transcript becomes `<session>.jsonl.zst` (Zstandard) and each recording
`<name>.<rate>.opus` (Opus at 32 kbit/s, about a twelfth of the WAV, by FFmpeg; without FFmpeg the
recordings stay WAV). Nothing waits on it: Jarvis searches and reads a compressed transcript as it
is, opening the chat restores its transcript, and playing a reply restores only that recording.

The sandbox of a profile's tools can write the folders `home/`, `data/`, `config/` and `state/` of its profile and
sees nothing else of it: not `chat.sqlite3`, which holds its chats. The folders with its settings,
memories, transcripts and checks are mounted by themselves, so it cannot put anything in their
place. The server follows no link in a profile and keeps any other
folder, such as `speech/`, open while it works there. It refuses a link: memories, settings and the
Spotify login behind it are not read or changed, and a transcript or recording stays where it is.

Transcripts cannot be turned off for a profile, and deleting a chat keeps its transcript. The
terms of use say so.

## Check and stop it

The public root should return 200 and anonymous /api/chats requests should return 401.
/auth/start and /auth/google/start should redirect to their configured providers with the public
callback. After linking, both sign-in methods open the same conversations and workspace.
If the linked sign-in had an account of its own, what that account shared goes offline.
To stop the site, stop its user service and
remove its proxy route and DNS record. Keep the private state and workspace images for a
later restart.
