# Browser chat

Jarvis Chat uses the Strata model already running on this PC. Approved Discord accounts get
their own conversations, persona, voice preference, memories and workspace.

## Run it

For a single-user preview at http://127.0.0.1:8765:

~~~sh
uv run python -m jarvis.webchat --local --state-dir /path/to/preview-state
~~~

For a tester site, save the Discord app's client_id and client_secret as a JSON object in a mode
0600 file. Register the HTTPS site's /auth/callback URL in Discord. Forward HTTPS to the loopback
listener with the original Host header.

~~~sh
uv run python -m jarvis.webchat --port 8767 --origin https://chat.example.com \
  --state-dir /path/to/private-state --discord /path/to/discord.json \
  --workspaces /path/to/large-drive/workspaces --fuse2fs /path/to/fuse2fs
~~~

Use --allow ID with the same state directory to approve a Discord user ID. Add --owner to mark
an owner account. Use --revoke ID to end that user's site sessions and stop future access.

An existing Cloudflare Tunnel connector on the tailnet can route the public hostname to a
private Tailscale TCP Serve listener on the PC. Publish only the authenticated port.

## Profiles and tools

Every tester worker has its own filesystem view, processes, and Jarvis state. A profile keeps up
to 100 conversations and 100 turns per conversation. Browser chat uses the written-agent
instructions and skills. Web search uses the host's configured search endpoint and Jarvis's
public-address checks.

Coding adds the programming prompt, a workspace skill, Bash and a larger reasoning and
tool budget. It uses the same loaded model. Commands have no network access and limits for
time, output and memory. Each workspace is an independent 10 GB ext4 image on the chosen drive.
Bubblewrap, the systemd user manager, mkfs.ext4 and fuse2fs are required for isolated profiles.

To offer Spotify, configure the Spotify app's client ID on the host, register the site's
/spotify/callback URL in the developer dashboard, and pass --spotify. Testers connect from
**Profile settings** and play through their own Spotify devices. Development Mode apps also
require Spotify's tester allowlist. The site's audio preference is stored for the profile.

## Page hosted apart

The page can be served by a static host such as Netlify while the backend stays on this PC,
reached through a tunnel on its own HTTPS name under the same site (for example the page at
chat.example.com and the backend at chat-api.example.com). Then the sign-in cookie keeps
working across both names. Build the page with tools/webchat_site.py --api <backend origin>
--out <folder>, deploy the folder, and start the backend with --origin <backend origin> and
--page <page origin>. Register the backend's /auth/callback and /spotify/callback with Discord
and Spotify. The backend answers the page's own requests (CORS with credentials) and no other
site's. GET /api/status tells anyone whether Jarvis can answer, without naming the model or
any profile. The page shows it in the header and on the sign-in screen.

## Terms of use

Before a profile can chat, it must accept the terms of use at /terms. The terms say what is
recorded, who may read it, how long it is kept and how to use the service. Acceptance is kept per
profile with its version in consent.sqlite3 in the state directory. When TERMS_VERSION in
src/jarvis/webchat/terms.py changes, every profile must accept the new terms. The page and the
version change together.

## Line, voice and diagnostics

Requests wait in one first-come line for the model (--slots, default 1). A profile has one
request in line or running at a time. While a request waits, the page shows how many requests
are ahead of it. A request at the front waits up to ten minutes while Strata is unreachable or
loading. It checks the model list only and generates nothing.

The microphone button records up to a minute in the browser. The page sends the recording as
16 kHz mono WAV, and Voxtype turns it into text using the voice's own settings
(voxtype-web.toml in Jarvis's config folder). The text appears in the message box to check
before sending. **Play** under a reply speaks it with Kokoro in the profile's chosen voice. With
**Speak replies** on, each new reply is played as it arrives. Each kind of speech runs one
request at a time.

**Diagnostics** shows the model and its state, the line and the profile's place in it, whether
speech is available, workspace use, the timings of the profile's last reply, the version and what
is recorded. It never shows paths, keys or other profiles.

## What is recorded

Each profile keeps its records below profiles/<profile>/state/jarvis/ in the state directory,
in the desktop Jarvis layout:

- transcripts/<session>.jsonl: one transcript for each chat, in the same format as the desktop
  transcripts (ADR 0036): each request, the model's steps, tool results and the reply;
- speech/<session>/: the chat's spoken requests (<time>-request.wav, with what Voxtype heard
  in the transcript) and spoken replies (reply-<hash>.wav, kept the first time a reply is
  played);
- speech/pending/: recordings turned into text but not sent yet, deleted after a day.

Transcripts cannot be turned off for a profile. The terms of use say so.

## Check and stop it

The public root should return 200, anonymous /api/chats requests should return 401, and
/auth/start should redirect to Discord with the public callback. A tester should keep the same
name, avatar and conversations between sign-ins. To stop the site, stop its user service and
remove its proxy route and DNS record. Keep the private state and workspace images for a
later restart.
