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
instructions and skills. Web search uses the host's configured search endpoint. A follow-up
can read a recent result from the same chat. Jarvis keeps those result links and numbers
with that chat, not with the whole profile. Links in earlier messages do not get permission
to open just because they appear in the conversation. Jarvis still checks the destination
before every fetch.

Coding adds the programming prompt, a workspace skill, Bash and a larger reasoning and
tool budget. It uses the same loaded model. Commands have no network access and limits for
time, output and memory. Commands, and Jarvis in a browser chat, see only the workspace and the
programs Coding offers: the shell and common command-line tools, Python, Node and npm, Perl,
Ruby, the C and C++ compilers, make, CMake, Git, jq, SQLite and curl, with the libraries and
headers those use. The rest of what the PC has installed stays out of sight, and commands cannot
read the PC's hardware details under /proc. Each workspace is an independent 10 GB ext4 image on
the chosen drive.
Bubblewrap, the systemd user manager, mkfs.ext4 and fuse2fs are required for isolated profiles.

To offer Spotify, configure the Spotify app's client ID on the host, register the site's
/spotify/callback URL in the developer dashboard, and pass --spotify. Testers connect from
**Profile settings** and play through their own Spotify devices. Development Mode apps also
require Spotify's tester allowlist. The site's audio preference is stored for the profile.

## Workspace files

The Files tab lists and previews files in the profile's workspace. Markdown is shown as
plain text, not rendered HTML. The preview accepts UTF-8 and UTF-16 files with a byte-order
mark. Use Download for other formats. To change a text file, ask in chat; the Files tab
does not edit files. Appending preserves a UTF-16 file's byte order and refuses files detected as binary.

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
loading. It checks the model list only and generates nothing. While a reply runs, the tester can
open other chats or start a new one; a dot marks the chat that is replying, and its reply is in
place when they come back to it. Sending waits until the reply is done.

The sidebar's delete button removes a chat from the profile's list, after a confirmation, while
no reply runs. The chat can't be opened again; its transcript and recordings stay, as the terms
of use say. The page names the signed-in person as Owner or Tester under their name.

The microphone button records up to a minute in the browser. The page sends the recording as
16 kHz mono WAV, and Voxtype turns it into text using the voice's own settings
(voxtype-web.toml in Jarvis's config folder). The text appears in the message box to check
before sending. **Play** under a reply speaks it with Kokoro in the profile's chosen voice. With
**Speak replies** on, each new reply is played as it arrives. Each kind of speech runs one
request at a time. A reply played again after the profile's voice changed is spoken anew in the
new voice.

## Images

When the model can read pictures, testers can attach images to a message (the attach button,
paste, drag and drop, or /image): PNG, JPEG, WebP, GIF or BMP, up to 10 MB and 24 million pixels
each, and up to 4 per message. The server decodes each one and saves it again as PNG or JPEG
from its pixels alone, which drops its metadata, comments and colour profile. It waits in
uploads/<profile>/ in the state directory, outside the profile's sandbox, until its message is
sent. Then it is removed from there and goes to the turn. A profile can have up to 16 images
waiting (64 MB at most; the oldest go first). One not sent within a day can't be sent any more:
it is deleted at the next upload or send of any profile, or when the service starts. A profile
can send 20 uploads in ten minutes, and one at a time; an upload has 15 seconds plus a second
for every 128 KB to arrive. The whole service decodes two images at once. When a message can't
be sent, the page puts its images back on it; once the server has taken them for a reply that
then fails or is stopped, the page asks for them again.

## Persona

Profile settings name the assistant, describe its personality and choose its voice. The voices
are grouped by accent and voice, and the chosen one is described under the menu: what it sounds
like and Kokoro's quality grade. The name is
the assistant's identity in the browser chat. The personality is given to the model as the
tester's description of how the assistant comes across, below every other rule, never as what it
is. The page shows the name on replies and in its status lines. Earlier replies in a chat are
sent back as history; the model is told that replies made under an earlier name or personality
don't bind it, so a chat carries on under the current settings.

**Diagnostics** shows the model and its state, the line and the profile's place in it, whether
speech is available, the PC's processor and graphics card by name with their load, workspace
use, the timings of the profile's last reply, the version and what is recorded. It never shows paths, keys or other profiles.

## Rename a workspace file

In **Files**, open a file and choose **Rename**. Its new name stays in the same folder and
cannot replace another entry. The server normalizes Unicode and refuses hidden names,
path separators and control characters. Wait for the profile's current reply to finish
before renaming.

## Memory

**Memory** lists the long-term memories Jarvis keeps for the profile (ADR 0040), newest first,
fifty at a time, or those that share a word with a search. Each shows what it is found by and
when it was saved and recalled; one saved while outside text (a page, a file, a command's
output) was in the request says so. Forget one with its bin, or tick several and choose
**Forget selected**. A memory is forgotten only as it was listed: one corrected since is kept
and the page says so. Forgetting wipes the words from the profile's memory file; the audit
log records only the numbers forgotten.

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
- speech/<session>/: the chat's spoken requests (<time>-request.wav, with what Voxtype heard
  in the transcript) and spoken replies (reply-<hash>.wav, kept the first time a reply is
  played);
- speech/pending/: recordings turned into text but not sent yet, deleted after a day.

Transcripts cannot be turned off for a profile, and deleting a chat keeps its transcript. The
terms of use say so.

## Check and stop it

The public root should return 200, anonymous /api/chats requests should return 401, and
/auth/start should redirect to Discord with the public callback. A tester should keep the same
name, avatar and conversations between sign-ins. To stop the site, stop its user service and
remove its proxy route and DNS record. Keep the private state and workspace images for a
later restart.
