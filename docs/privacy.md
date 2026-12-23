# What Jarvis keeps and sends

The CLI sends [Jarvis instructions](reference/chat.md#jarvis-instructions) with model requests.
Keep secrets out of them. To name an untitled session, the CLI sends the same gateway
up to three recent requests and replies, at most 800 characters each. The title request
omits tool calls and results. The CLI saves reply timings locally with the session name.

When an editor opens or resumes an ACP session, the CLI asks the gateway for the
model name. The lookup sends no project paths or conversation text. The gateway
can return the model family and version alongside its public ID.

The gateway receives search terms, subreddit names, Reddit post IDs and page URLs. Its search provider
receives the query and websites see the host’s request. If a Reddit listing or post cannot
be read, the CLI can send a site search with the public community name and post ID.
For a public news or release page without readable text, a site search can include
the domain, section path and numeric article ID. Both searches omit the original
query string and fragment. Web results are untrusted input.
A search can also open up to three of its results. The gateway reads them, as it does a page you name.
For the weather, the CLI asks Open-Meteo directly: `geocoding-api.open-meteo.com` gets the city you name,
`api.open-meteo.com` gets its coordinates, and both see your IP address. The time sends nothing.
The terminal keeps limited tool details in memory so you can expand earlier
groups in the open transcript. Calls appear with their command, path or address. Recognizable
secrets are masked. These details are gone when the terminal closes.
Large pastes stay out of the input history file. Submitted text can still appear in the
saved conversation.

Before a look-up leaves, the served model judges it with your own words from that request, unless the server is yours
([ADR 0079](adr/0079-two-uses-the-web-is-refused-for.md)). The server keeps those words in memory for five minutes
and writes neither them nor the result to a log. Look-ups in Jarvis Web are judged in the same way.

In the CLI, dragging across text copies it to the system clipboard. Clicking a web
link opens the destination in your browser. Ctrl+V reads the clipboard. Pasting
a single local image or video path loads that file into the draft. On Linux and
macOS, Jarvis opens each directory without following links. On submit,
Jarvis sends re-encoded images or four silent video frames through the gateway.
The CLI keeps attachment names in the conversation. It excludes media bytes from
the saved chat and ignores generated labels when checking what you authorized.

Jarvis runs on your PC and can use Strata on another machine you own. This page lists what Jarvis
writes to disk, what leaves the PC and how to remove it.

## What stays on your PC

| What | Where | What it holds | Kept for |
|---|---|---|---|
| Config | `~/.config/jarvis/config.toml`, with `strata-profile.json` (the model server's run config) and `voxtype.toml` (Jarvis's own Voxtype settings) beside it; folder 0700, files 0600 | Your settings, including your Spotify app's client ID (there is no client secret). Saving, `jarvisctl setup` and starting the voice service make the folder and its files private. `jarvisctl doctor` only reports which of them other users can still read, with the command to narrow them; it changes nothing. | Until you change it. |
| Strata API key | `~/.local/state/jarvis/`, mode 0600 | `strata.env` for local mode. With a remote model, `strata-backend.env` holds the backend key and `strata-remote.json` holds the client's copy bound to its URL. | Until you delete the file; `jarvisctl setup` makes a new one. |
| Spotify tokens | `~/.local/state/jarvis/spotify-token.json`, mode 0600 | The access and refresh tokens from `jarvisctl spotify-login`. | Until you remove them or run `jarvisctl forget --everything`; the refresh token lasts until you revoke Jarvis on Spotify. |
| Audit log | `~/.local/state/jarvis/audit.jsonl`, mode 0600 in a 0700 folder | Every request as transcribed or typed (a paste in the chat included), the model's tool calls, each policy decision and each result (with the start of each page or file Jarvis read, its own configuration files included, and of the programs and window titles `find_processes` listed). What `write_file` puts in a file is not in it: only its length and SHA-256. The same goes for the words of a note (`remember`) in its call and result. A token-shaped secret in any of it (a private key, a GitHub, OpenAI-style, Slack or AWS key, a bearer token, a JWT, the password in a URL) is masked as `[redacted]` before it is written, so it is not in the log, the chat archive's logs or `jarvisctl archive` either; the model still reads the text whole. With PC audio on, it also holds what other people said in it to wake Jarvis; what `pc_audio_listen` heard for you is in its tool result only as a length and SHA-256, but the reply Jarvis gives about it is recorded as written, like every reply. At 5 MiB it moves to `audit.jsonl.1` and a new one starts; the five older logs are kept (`.1` the newest, `.5` the oldest) and the one before them is deleted, so at most about 30 MiB. While the voice speaks, a `saying` line holds the reply's words passed to the speaker so far, as the reply line does once it ends. Each move of the voice loop gets a `voice_state` line (the state and whether the speech came from you or PC audio), and each spoken request a `voice_timing` line of numbers only (seconds per stage), never its words; a microphone request dropped because a PC capture of the same words is answered instead (`pc_duplicate_dropped`) is one more line of numbers (the overlap and the echo check's scores). | `privacy.keep_days` (30 days), checked when Jarvis starts and at each rotation, not continuously (every event, update and plugin status events too); also at most about 30 MiB. |
| Reminders and scheduled requests | `~/.local/state/jarvis/schedule.json`, mode 0600, with `schedule.json.lock` beside it | The words of each reminder and scheduled request as the model wrote them from your request (at most 50, 200 characters each), with when it is due and how it repeats. A one-off job is removed once it is said or done, a repeating one when you cancel it. Each job's latest result (how and when it last ran) is kept beside it, with the job's words, while the job is listed and for a day after it ran; at most 100, and cancelling a job drops its result. The audit log also holds the words, in the `schedule_add` call that set the job, and records each job coming due or missed by its number only. | Until due or cancelled; a result for a day after it ran. |
| PC-audio authority | `~/.local/state/jarvis/pc-audio-authority.json`, mode 0600 | The monitored app names and whether you granted them tool access. The voice service restores it for the same sources after a restart. Your grant and revocation are also audited. | Until you revoke the grant. |
| Conversation | `~/.local/state/jarvis/conversation.json`, mode 0600 in a 0700 folder, with `conversation.json.lock` beside it | With `[channels] shared` on (the default): the conversation the voice service keeps (ADR 0035), until you clear it: each request you made by voice and its reply (a spoken reply as far as it played), what was done and looked up, a summary of older turns, and with `memory_detail = "full"` (the default) each request's tool calls and results as the model read them: whole pages, file text, command output and text written to files. Never a request heard in PC audio. Asking Jarvis to forget the conversation empties it. The first time, it starts from the conversation an earlier version's chat window saved, and the older `shared-turns.jsonl` is deleted. | Until cleared, and `privacy.keep_days` after it was last used (30 days), checked when Jarvis starts. |
| Action count | `~/.local/state/jarvis/actions.json`, mode 0600 | The times of the side-effecting actions of the last minute (`boundaries.actions_window_s`), shared by the voice service and the chat to cap how many run. No names or words. | 1 minute. |
| Restart note | `~/.local/state/jarvis/voice-restart-pending`, mode 0600 | An empty marker the chat leaves when a setting changed while a spoken request was under way; the voice service restarts itself once it is idle and deletes it. It holds no text. | Until the voice service restarts. |
| Spoken hand-off to the old chat window | the audit log, as `chat_handoff_received` | Written only by earlier versions: the words you said for the open chat window (`chat_handoff_received`) and each refused hand-off (`chat_handoff_refused`). | As the audit log. |
| Chat conversation | `~/.local/state/jarvis/chat-conversation.json`, mode 0600 | Written only by earlier versions' chat window. Removed once its talk is copied into the voice service's conversation. It holds what that window remembered between sessions: each request and reply, what was done and looked up, a summary of older turns, and with `chat.memory_detail = "full"` (the default) each request's tool calls and results as the model read them: whole pages, file text, command output and text written to files, within `chat.memory_tokens`. With `[channels] shared` off speech keeps its conversation in memory only and this file stays until it is too old. | Until copied into the voice service's conversation, and `privacy.keep_days` after it was last used. |
| Long-term memory | `~/.local/state/jarvis/memory.sqlite`, mode 0600 in a 0700 folder | The facts you asked Jarvis to keep, and the lasting ones you told it in passing (`memory_save`, [ADR 0040](adr/0040-long-term-memory.md)): at most 100,000 lines of up to 300 characters, each with the words you might ask by, when it was saved and changed, whether outside text was in the conversation then, and the last ten days it was used. Nothing is written from anyone's words but yours: a lasting fact you tell Jarvis about yourself, your people, things or plans is kept even when you did not ask, and the reply says so; a passing remark, someone else's text and what is already kept are not. A text shaped like a key, a token or a card number is refused (by its shape: a password said in plain words is not recognised, and a refused text is still in that day's transcript as what the model tried to save). Only your own request reads or changes it, never one heard in PC audio or a scheduled one; with each of your own requests Jarvis looks your words up and gives the model the few memories that bear on them (at most three), for that request only. What the model then says of one in its answer is part of the conversation like any reply. Forgetting or correcting one wipes its words from the file; with `[tools] memory = "rust"` a copy from before the first change, `memory.sqlite.jarvis-before-first-change` (mode 0600), goes with it, or after 30 days, and Jarvis says so when it cannot delete it; the audit log holds a memory, its topics and what was searched for only as a digest and a length. `jarvisctl memory` lists, searches, corrects and forgets them at your terminal, and `jarvisctl memory --unused 180` lists what was not used for half a year. | Until you ask Jarvis to forget one, `jarvisctl memory forget`, or `jarvisctl forget --everything`. |
| Notes | `~/.local/state/jarvis/notes.json`, mode 0600 | The standing instructions and preferences you asked Jarvis to keep for good (`remember`): at most 40 short notes of up to 200 characters each, with the time each was written (a lock file beside it), read into every request's instructions by voice and in the chat. Forgetting the conversation leaves them; ask Jarvis to forget a note, or delete the file, to remove them. | Until you ask Jarvis to forget them. |
| Chat input history | `~/.local/state/jarvis/chat-history`, mode 0600 | Written only by earlier versions' chat window: the last 1000 lines you sent in it, for ↑, with the text you pasted into each kept beside it so a long paste brought back still counts as pasted. | The last 1000 lines, and `privacy.keep_days` after the last one was typed. |
| Chat archive | `~/.local/state/jarvis/chat-archive/`, folder 0700, files 0600 | Every chat conversation, for `/resume` and for reading back: three files each, the conversation as the model remembers it (with which parts came from outside text or your files), a log of the window's own events (your requests, the steps and tool results with their text, the replies, the times) and its name, times and number of requests. With `chat.memory_detail = "full"` (the default) the conversation file also holds each request's tool calls and results: whole pages, file text, command output and text written to files, in each of up to `chat.archive_keep` conversations. Written after each request, and on `/clear`, `/resume` and when the chat closes if something changed; opening and closing the chat with nothing new writes no copy. `/clear` starts a new conversation and leaves the archived one in place. Only the newest `chat.archive_keep` (50) are kept, older ones are deleted; with `0` the chat keeps none and deletes those kept before when it opens. `/forget all` in the chat deletes them all and forgets the conversation in the window too, as `/clear` does, so none of it is archived again; it waits while a request runs. Deleting the folder removes them as well. | `privacy.keep_days` after a conversation was last written (30 days), and the newest `chat.archive_keep` (50). |
| Host editor sessions | `~/.local/state/jarvis-host/acp-sessions/` | Written only by earlier versions: the conversations of the host's editor front end, which is gone ([ADR 0088](adr/0088-the-terminal-client-is-the-only-acp-front.md)). | `privacy.keep_days` after a conversation was last written (30 days). `jarvisctl forget --everything` deletes them, and so may you. |
| CLI notes | `memory/` in the client state folder, files 0600 in a 0700 folder | What you told the CLI to remember: `everywhere.md` for every folder and one file per project, named by a digest of its path. Each line is a note of up to 300 characters. The notes go to the model with every CLI request except from editors ([ADR 0062](adr/0062-cli-split-inline-tui-and-server-side-wake.md)). | Until you ask Jarvis to forget a note or delete the file. |
| CLI editor sessions | `sessions/editor/` in the client state folder | See [CLI recovery](#cli-recovery). | Up to 200 recent sessions, subject to `privacy.keep_days`. |
| CLI calls | `sessions/callers/` in the client state folder | What the people in a call asked with `jarvis --pc-audio`, and the answers ([ADR 0078](adr/0078-callers-talk-to-the-terminal-client.md)). No other chat reads them. | `privacy.keep_days` after the last request, when the next chat or call opens in the terminal or an editor. A call that still runs stays, and what opens says when one could not be deleted. |
| Service log | The systemd journal (`jarvisctl logs`) and `~/.local/state/jarvis/strata.log`, mode 0600 (`jarvisctl setup` and the voice service narrow one an older version made 0644) | What Jarvis did, how long it took and how it went wrong, not what you said, wrote or got back ([ADR 0074](adr/0074-one-log-format-for-every-program.md)). At `JARVIS_LOG_LEVEL=DEBUG`, each request's sound levels as numbers (`levels:`), never the sound. `strata.log` is the model server's own. | The journal's own limits. Once `strata.log` passes 20 MB its newest 20 MB move to the diagnostic log files. `jarvisctl forget --everything` empties it. |
| Diagnostic log files | `~/.local/state/jarvis/logs/<local date>/<time>-<command>.jsonl`, and `<time>-strata.log` for the model server's, folders 0700, files 0600 | The same records as the service log, one JSON line each, also those of Jarvis Web and the programs Jarvis starts, with their time, level and program, and inside a request its ID, session, channel, source and, in Jarvis Web, the account's opaque ID ([configuration](configuration.md#logging-the-log-files)). They hold event names, numbers, durations and the kind of an error with its place in the code. They leave out the words of requests, replies, pages and files, addresses with their query, e-mail and network addresses, and an error's own message, which may repeat any of these. Token-shaped secrets are masked as in the audit log. Nothing is sent anywhere. | `logging.keep_days` (7) date folders: today's and those before it. The older ones are deleted when a command starts logging and at each rollover, and the oldest sooner when all of them pass `logging.max_total_mb` (500 MB). `privacy.keep_days` does not apply. `/forget all` and `jarvisctl forget --everything` delete them. |
| RVC speech conversion | `$XDG_RUNTIME_DIR/jarvis/rvc-*/`, private temporary folder | The local worker reads one synthesized WAV at a time and returns converted PCM over a pipe. It removes each input WAV after conversion. Jarvis removes the worker folder when it stops the worker. | Seconds: deleted after each conversion. |
| Session transcripts | `~/.local/state/jarvis/transcripts/`, folder 0700, files 0600 | Unless `privacy.transcripts` is off: each session whole, as it happens ([ADR 0036](adr/0036-session-transcripts.md)): what you said or typed and the pictures you sent (`pictures/`), the model's thinking, words and tool calls, every tool's whole result (shell output and written files included) and each reply, with token-shaped secrets masked as in the audit log. A tool call's arguments that are no readable JSON are kept only as their length. A request heard in PC audio is kept too, in your session, marked as heard there and never as your words, and read back as outside data ([ADR 0036](adr/0036-session-transcripts.md), amended 2026-12-03). Left out: what a tool heard there (only its length), and the model's thinking and tool arguments after it heard PC audio. Jarvis gives them to the model only for your own requests: the newest eight sessions by your own first words (never a paste), and what `search_transcripts` finds when you refer to an earlier conversation. That goes to the configured model; nothing else is sent anywhere. | `privacy.keep_days` after it was last written (30 days); `/forget all` and `jarvisctl forget --everything` delete them. |
| Output recordings | `~/.local/state/jarvis/recordings/`, folder 0700, WAV files 0600 | Up to five minutes of audio Jarvis sends to its player, after you ask it to record. The voice service saves it when you ask it to stop or it shuts down normally. The file contains the player input with idle time omitted. | `privacy.keep_days` after it was saved (30 days). |
| Songs handed to the voice service | `~/.local/state/jarvis/songs/`, folder 0700, WAV files 0600 | A song the chat made, for the voice service to play (ADR 0018): the sound, the words it sings with the seconds each is sung in, and how many times it plays. The voice service reads the file and removes it at once, whether it plays the song or refuses it (a file that is not one the chat wrote, too big, a link, or another user's); the chat removes one the service did not take. Only a file the chat just made is ever there, so the folder is normally empty. | Until the service reads it, which is within a second or two with the voice service running. |
| Wake clips | `~/.local/state/jarvis/wake-clips/`, folder 0700, WAV and JSON files 0600 | Only with `audio.keep_wake_clips` on (off by default): for each wake at the microphone, up to 3 s of what the wake word model scored and about a second after it, with the model's name, its score, the score it needed, the time and how the wake ended; and, for the up to three tries at the wake word before it that fell short of its score (the owner's likely missed attempts, 1 to 15 s earlier), about 2 s of audio around each try's peak with its model, peak score, threshold and seconds before the wake (`near-*` files). While it listens idle with the setting on, Jarvis also holds the last 20 s of microphone frames in memory only, and counts each try in the audit log as numbers (`wake_near_miss`: model, score, how many were left out; at most one every 5 s), never audio. That audio is your microphone: the start of your request is in it, and so is whatever else the room or the speakers were playing ([ADR 0038](adr/0038-keep-wake-clips.md)). | The newest 200 wake clips and, apart from them, the newest 200 near-miss clips, and `privacy.keep_days` after one was saved (30 days). |
| Voice library | `~/.local/state/jarvis/voice-library/`, a folder 0700 per UTC day, WAV and JSON files and each day's `index.jsonl` 0600 | Only with `audio.keep_request_audio` on (off by default): every activation keyword heard, at the microphone or in PC audio, as two recordings sharing one id: about 5 s of what was heard before the keyword, the keyword and about a second after it; and the request, from the end of the keyword to the end of what was said. Beside them, where it was heard (the PC-audio app when only one is listened to), the wake word and its scores, the time, the transcript session, how the request ended and its transcript. A follow-up without the keyword is not recorded. A PC-audio activation is someone else's voice and words ([ADR 0044](adr/0044-voice-library.md)). The microphone's recordings hold whatever else it picked up, in the 5 s before the keyword too. Written 2 s after each activation, on a thread of its own. Nothing is sent anywhere; `tools/voice_library.py` exports training sets from it to a folder only you can open. | Until `audio.request_audio_max_gb` (5 GiB) is reached, then the oldest go first; `privacy.keep_days` does not expire it. `/forget all` and `jarvisctl forget --everything` delete it. |
| Plugins | `<data_dir>/plugins/` (`data_dir` is in the config; never read or written by the file operations) | Only after you enable a plugin: the Git repositories of its marketplace and, for a plugin kept elsewhere, its own, as downloaded ([ADR 0027](adr/0027-skill-plugins.md)). Jarvis reads only their skills; the copy before the latest update stays beside as a hidden `.old` folder until the next one. The folder is not private data of yours; remove it with `jarvisctl plugins uninstall` and deleting the folder. | Until `jarvisctl plugins uninstall`. |
| Web verification | `state/jarvis/checks/<session>.json` inside one profile, mode 0600 | Up to 64 KiB per chat for the last run, including hashed action receipts, file and build revisions, bounded observations and remaining failures. The worker keeps up to 4 MiB of earlier file contents for undo in memory during a turn. Neither these bytes nor private preview screenshots are workspace files or shared artifacts. | Until the next run replaces the record or you delete the chat. Unresolved checks can carry over. |
| Web chat settings | `web-preferences.json` inside one profile, mode 0600 | The appearance and chat settings the account changed: theme, text size, contrast, motion, spacing, links, how replies appear, what speaking during a reply does, time format and whether to notify. | Until the profile is deleted. |
| Web chat sessions | `access.sqlite3` in the web chat service's state folder | For each signed-in browser: its name and system (such as Firefox and Linux, never the full user agent), when it was last used, and a hash of its session cookie. | Until it signs out, is signed out from **Settings → Account**, or is not used for 14 days. |
| Web chat recordings | `state/jarvis/speech/` inside one profile, folders 0700, files 0600 | Each spoken request sent from the page, with its words in the chat's transcript, and each spoken reply. A recording turned into words but not sent yet waits in `pending/`. What a signed-in computer dictates is turned into words and not kept. | As long as the chat's transcript. An unsent recording goes within about 30 hours (after a day, at the next six-hourly tidy-up), or sooner when 16 newer ones wait. |
| Web chat queue | `queues/<profile>.json` in the web chat service's state folder (`--state-dir`), outside the profile's workspace, mode 0600 | Only after a signed-in profile queues a message ([ADR 0055](adr/0055-webchat-queue-on-the-server.md)): each waiting message's words, its chat, how its reply is made (speech, audio format, thinking effort, whether the sender is the owner) and when it was queued, up to 20 per chat and 40 per profile. The browser session that queued it is never written. | Until it is sent, removed or its chat is deleted. Signing out of the browser that queued it deletes it, and signing out of any browser deletes what a restart left with no known browser. Revoking the profile deletes the whole file. The file is removed when the queue is empty. |
| Speech test set | The folder `jarvisctl speech-test` was given (`speech-test` in the data folder by default), mode 0700, files 0600 | Only when you run `jarvisctl speech-test record`: each request you said as a WAV file, with the card, the words you confirmed or typed and its sound levels (`set.jsonl`). `score --out` writes what was heard to the file you name, mode 0600. Nothing is sent anywhere; delete the folder to remove it. | Until you delete the folder. |

On the host, `privacy.keep_days` (default 30, `0` keeps it all) is how long the audit log, the conversations, the chat
archive, the old host editor sessions, the session transcripts, the typed history, the shown pictures, the output
recordings and the wake clips are kept:
what was last written longer ago is deleted when Jarvis starts (the voice service or `jarvisctl -p`),
and the audit log and the chat archive drop it again as they rotate and save. Age is
checked at those moments, not continuously: a log left alone, with Jarvis not started, is not trimmed until
the next start, and a file may outlast its days by as long as Jarvis was off. Every event in the audit log
expires the same way, the update, Strata update and plugin status events included. Notes, reminders,
the persona, the voice library and your settings stay until you remove them.

A state file Jarvis cannot use (damaged, not text, not private or from a newer version) is set aside beside it as
`<file>.bad-<time>` (mode 0600, the newest three). `jarvisctl forget --everything` deletes these copies with their
files; `/forget all` and `keep_days` also delete the conversations' copies, and `keep_days` an archived
conversation that cannot be listed once all its files are that old.

`privacy.audit_text = "digest"` makes the audit
log keep only the length and SHA-256 of the words in it (requests, replies, a tool call's text arguments
and results), the way what `write_file` puts in a file already is; it then has no words for `jarvisctl archive` or
the chat's activity lines to show. The remembered conversation, the chat archive, the session transcripts and the notes still hold
the words, since Jarvis needs them. [Configuration](configuration.md#privacy-what-is-kept-and-for-how-long)
has both keys.

Audio is held in memory. Each request is written to a private temporary file for Voxtype to transcribe and
deleted straight after, or sent to your own speech server ([What leaves your PC](#what-leaves-your-pc)).
The words to speak, the recordings to clean or transcribe and the sound Jarvis Web
listens to for the wake word go to `jarvisctl speech` over a socket only your user can open. It keeps and logs none of them.
Captured PC-audio requests wait in RAM for transcription. Pausing or suspending
clears that queue.
Wake clips are the exception you choose: `audio.keep_wake_clips` is off by default, and on, it saves what the
microphone heard in about the 3 s before and the second after each wake, and about 2 s around each of up to three earlier tries that fell short of the score. That includes whatever your speakers
played then and the microphone picked up, other people's voices in a call among it, also with `listen_to_pc`
on: turn it on only if you accept that. No clip takes audio from the PC-audio stream, and Jarvis drops a wake
its PC wake word heard too, one whose request your speakers played (#86), one in the follow-up window while PC
audio held speech, and one that dictation takes. A wake not yet 2 s past its end when
Jarvis stops is not written.
The voice library is the other exception you choose: `audio.keep_request_audio` is off by default, and on, it
saves every activation keyword heard, yours at the microphone and other people's in PC audio, with the request
after it and the words Jarvis made of it, until its size cap; see the table above. The session transcripts keep
the requests heard in PC audio as text, marked as heard there.
With PC audio on, what `pc_audio_listen` hears for you (up to a minute) is held in
memory until it is transcribed, and written to such a temporary file only while Voxtype transcribes it. With
`audio.pc_audio_recall_s` set (10 by default; 0 is off), the last that many seconds of PC audio (60 at most) are
also held in memory while a stream plays, each frame dropped as a newer one comes, so Jarvis can tell you what
was just said. Nothing is held while Jarvis is paused, PC audio is muted or Jarvis speaks, and a pause, a mute
or the end of the stream drops it
([ADR 0015](adr/0015-listen-to-pc-audio.md)). Separately, with PC audio on, the last 10 s of it are always held in
memory the same way, so Jarvis can tell a voice your speakers played into the microphone from your own (#86).
They are only compared with each request heard at the microphone, as numbers, once: never transcribed, written,
read by the model or kept with the request. Silence is held in their place while Jarvis speaks with every output
listened to; a pause, a PC audio mute or a suspend drops them, and they go about 10 s after the stream ends (a request echoing a
call's last words is still checked). A copy taken for a request goes once it is checked, or once it is 10 s old. The words heard are not kept in the
remembered conversation after the request that heard them, even with `agent.memory_detail = "full"`; Jarvis's
reply about them is remembered like every reply.

Requests heard in PC audio, and Jarvis's replies to them, are kept in a conversation of the call's own, in
RAM only, so a caller's follow-up has what was said before it. It is never saved, shared with the chat
or read by your own requests, and it is forgotten after 5 minutes without a request from the call, when
you ask Jarvis to forget the conversation, and when Jarvis stops ([ADR 0003](adr/0003-pc-audio-is-not-the-owner.md)).

Under your grant ([ADR 0031](adr/0031-pc-audio-authority.md)), what people heard in PC audio ask for runs as
your own request would, with five exceptions that are refused for them in code: changing the volume (the
PC's or Spotify's; asking what it is still works), changing how Jarvis talks (its style or reply language), a serious action such as shutting down the PC, running a
shell command (`pc_shell`), and closing a window or stopping a program that a request heard in PC audio did
not open (it may also focus, move, float or fullscreen only a window it opened).
`JARVIS_DEBUG_AUDIO_DIR` saves the owner's microphone requests there
(mode 0600) for debugging. Output recordings are independent of this setting.

`jarvisctl archive PATH.zip` writes a private copy of retained request and reply text from the chat
archive and audit logs. Each new `jarvisctl -p` invocation has its own transcript. Older ask entries
share one transcript if the logs lack session tags. The export reads the recordings folder for
Jarvis WAVs and includes microphone WAVs from `--input-recordings DIR` or the
`JARVIS_DEBUG_AUDIO_DIR` set in the calling shell. The ZIP groups
WAVs by speaker. A microphone recording named in the audit log is listed by its request, and a Jarvis
recording is listed in the session that saved it. Recordings without an audit entry are included by
speaker. Export with Jarvis off for a snapshot between requests. The ZIP is a separate copy. Delete
it separately when you no longer need it.

By default the model runs in the `jarvis-strata` service on `127.0.0.1` and model requests stay on this PC.
With `audio.speech_server` set (off by default), every recording Jarvis transcribes goes to that machine of
yours: your requests, requests and listens in PC audio with other people's voices in them, the web
chat's recordings and the sound of videos. The vocabulary hint, with your artist names, goes along. It travels
inside Tailscale's encrypted link and nowhere else. When the machine does not answer, nothing is transcribed.
The service Jarvis ships for it keeps no recording and no transcript ([speech-server.md](speech-server.md)).
`tools/voice_clone.py` makes a voice from recordings on this PC and sends none of them; what it then speaks goes to
that machine too, to check its words. New voice files include SHA-256 fingerprints of source WAVs to detect reuse during evaluation.
The voices stay in `<data_dir>/voices/cloned/`, readable only by you,
until you delete them: `jarvisctl forget` does not ([ADR 0059](adr/0059-clean-speech-and-clone-voices.md)).
With the Azure wake word on, the audio Jarvis listens to goes to a helper process on the PC that runs
Microsoft's Speech SDK in a namespace with no network, so neither the audio nor the SDK's telemetry can go
out over the network. It still runs as you, so it can read your files and local sockets; it only cannot
reach the network ([ADR 0010](adr/0010-azure-keyword-wake-word.md)).
Jarvis sends no telemetry and checks for no updates. Microsoft's ONNX Runtime, which runs the voices and the
wake words, has usage reporting of its own; Jarvis turns it off before the library loads (`ORT_DISABLE_TELEMETRY`).

Browser chat ([ADR 0046](adr/0046-browser-chat-profiles.md), [setup](web-chat.md)) keeps each tester's
records in their own profile, below the state directory the operator chooses. That covers a transcript
of every chat, the images attached to it (re-encoded without their metadata, once, with the transcript),
spoken requests with what Voxtype heard, and a spoken recording of every reply, in each voice it
was played in. An image waits outside the profile until its
message is sent; one not sent within a day is deleted at the next upload or send, or when the service
starts. It keeps a hash of their approved email, their Discord ID if they use Discord, a hash
of their Google account ID if they use Google, their sign-in names and avatar addresses, and
when they accepted the terms. Discord and Google verify sign-ins and supply those account
details. Jarvis stores a hash of the browser’s sign-in token. A session ends once it
is unused for 14 days, or earlier if the tester signs out or their access is revoked. Their speech
is transcribed on the machine `audio.speech_server` names, or on this PC when it names none, and spoken on this PC. Speech is sent
while it is said, and kept only once it is finished and holds words. With hands-free listening on, the
browser itself listens for the wake word, with the model files it fetches from Jarvis and keeps:
what is said before one is neither sent nor kept
([ADR 0058](adr/0058-webchat-live-speech.md)). Web searches, pages Jarvis reads, and Spotify requests for
connected accounts also reach outside services.

The chat database keeps a bounded list of recent search result links and hashes of links
admitted from the tester's own request so follow-up turns can read them. These records stay
on this PC, in that chat. Removing the chat deletes these records but keeps the transcript.

The sandbox profile ([ADR 0043](adr/0043-sandbox-environment.md)) keeps its own copy of all of this in
`~/.config/jarvis/sandbox/` and `~/.local/state/jarvis/sandbox/` (mode 0700): its memory, conversation,
transcripts, reminders, notes, persona and audit log. It reads nothing from yours, apart from the
`profile` file that records which one is in use and a copy of the model server's key made when it is
chosen. `jarvisctl forget` and `jarvisctl archive` act on the profile in use, with one exception: run in
live, `jarvisctl forget`, the chat's `/forget all` and the days kept (`privacy.keep_days`) also delete the
sandbox's session transcripts, and live reads the sandbox's transcripts back, each marked `(sandbox)`, as
text from outside (what people heard in PC audio may have steered). The sandbox reads only its own.

### CLI recovery

`jarvis acp` keeps editor conversations separate from terminal sessions. The
private files in `sessions/editor/` contain requests, answers and, by default,
tool calls and results. These can include file text and command output.
The client saves the effort, project identity, trust state and a digest specific to the server and
device sign-in. A new login cannot reopen the old threads. The editor receives
tool status, local paths, both versions of a file for edit review and command details.
It may keep its own history.

Opening a session prunes old editor conversations. `privacy.keep_days = 0`
disables age expiry. `chat.archive_keep = 0` disables saving editor conversations
and removes closed ones when a session opens. The client’s `jarvis archive` omits
the editor folder. `jarvis forget --everything` removes it. Closing a thread alone leaves its saved history in place.

The client keeps private records in `sessions/recovery/` under its state folder.
They can contain request text, progress, check results, paths of changed files and
the previous bytes of files Jarvis edited. When the active record fills up, the client
keeps hashes of earlier successful actions and the latest available undo record
per file. It keeps unresolved actions in full. Once the smaller record is saved,
Jarvis removes superseded copies that no remaining undo or action uses.
The per-session budget is 16 MiB.
The client removes files older than 24 hours when it next opens a runtime.
`jarvis archive` omits this folder. `jarvis forget --everything` removes it
with the sessions. `jarvis uninstall` deletes none of this and says where it is.

Preview measurements, page text, control names, browser errors and console messages can enter
the conversation and reach the model gateway. In interactive CLI chat, opening
or resizing a preview also sends a screenshot of the isolated viewport to the
model. Jarvis can request another after interacting with the page. Visible
content can include personal details, so use sample data in public assets.
The browser runs with a fresh profile and has no access to desktop windows
or browser sessions. The CLI strips image metadata and keeps screenshot bytes
out of tool text and the audit log. Use `--read-only` or set `preview_open`
to `"deny"` in the client's `[boundaries.classes]` to disable previews.
The audit log’s version 1 tool outcomes contain categories, timing and a random
attempt ID. Other audit events follow the configured text policy.
The client keeps its audit log by the same rules as the host: events older than `privacy.keep_days` (default 30, `0`
keeps them all) go when a session starts and when a full log is moved aside, at 5 MB with five older ones kept. With
`privacy.audit_text = "digest"` words are kept only as their length and SHA-256.

## What leaves your PC

In the sandbox, a caller heard in PC audio can make Jarvis search the web, read a page or search Reddit
without the owner's grant, so the words that reach those tools go to the search provider, as any search of
yours does. This is accepted and documented here and in [SECURITY.md](../SECURITY.md). Nothing of yours can
leave this way: the sandbox reads none of your data.

With [a remote Strata model](configuration.md#model-on-another-machine), the model request goes to
your backend. It can include the system prompt, transcribed or typed requests, remembered conversation,
the memories from long-term memory that bear on a request or that a search finds, tool descriptions, tool
results such as file excerpts or command output, and pictures you attach.
Model replies and tool calls travel back to the client. The Strata bearer key goes with model requests
and with health and capability checks, including at client startup. Microphone recordings, wake-word
processing, Spotify credentials and local audit files stay on the client. The backend and any HTTPS
proxy you set up can read the request; check how those services log and retain data. A forwarded
loopback connection travels through SSH. Direct HTTP requires explicit opt-in and relies on your
network for confidentiality.

Installation downloads code from GitHub and locked packages from PyPI. The installer and `jarvisctl update --apply`
also download Jarvis's Rust programs from its GitHub releases. To check them, `gh` gets Sigstore's public keys from
`tuf-repo-cdn.sigstore.dev` and `tuf-repo.github.com`. When Cargo builds them instead, it gets their locked crates from
crates.io. `tools/get_models.py` (run by the installer) fetches
the pinned GitHub model assets. `jarvisctl update` contacts the configured Git remote and applying an
update may download locked packages. The daily timer does this after you opt in. These operations
send their normal download requests and do not upload your Jarvis settings, audit log, audio or
requests.

With a Strata on this PC, `jarvisctl doctor` and `jarvisctl update` read Strata's signed update feed on
GitHub releases (`strata update --check`), and `jarvisctl update --apply` downloads the newer engine or
Control Strata offers. These requests carry nothing of Jarvis's.

In a trusted GitHub checkout, the interactive terminal uses your installed `gh` to ask
GitHub Actions about the current commit once a minute. The query includes the repository
from `origin` and the commit ID. It sends no file contents or local test output. Set
`chat.project_line = false` to turn off these checks. Resource readings stay on this computer.

Plugins: while `plugins.enabled` is empty (the default) Jarvis contacts nothing for them. Once you enable
one, `jarvisctl plugins install`, `jarvisctl plugins update` and `jarvisctl update --apply` (so the daily timer, when
`plugins.auto_update` is on) run `git clone` and `git fetch` over https against the marketplace repositories
named in `plugins.marketplaces` (`github.com` for an `owner/repo`) and the repositories their entries name.
Git sends nothing of your settings, audit log, audio or requests, and reads none of your own Git
configuration; the host sees your address and the repository asked for. A new commit is used only after
`plugins.cooldown_days`; Jarvis keeps when it first saw each one in `<data_dir>/plugins/.seen.json`.

Spotify, once you have run `jarvisctl spotify-login` with your own Spotify developer app
([ADR 0005](adr/0005-local-only.md)):

- `accounts.spotify.com`: the login (PKCE) and the token refresh.
- `api.spotify.com`: playback commands, the volume, the device list, searches built from your words ("play
  Glass Harbor" searches for "Glass Harbor"), saving a song when you ask Jarvis to like it, and reads of your
  playlists, liked songs, top artists and tracks, followed artists and recently played tracks, used to match
  what you ask for and to teach speech to text your artist names.

What Spotify does with that is set by Spotify's own privacy policy.

Questions that need the outside world ([ADR 0007](adr/0007-outside-services-for-answers.md)):

- **Weather and the time abroad**: `api.open-meteo.com` gets your home's coordinates (`[weather]`) or the
  place you name; `geocoding-api.open-meteo.com` gets a place name to look up (your home's name once per
  run when no coordinates are set). A place that holds a password or a key is never sent, and after Jarvis read text
  from outside none with an e-mail address, a phone number or a private address. The time here is read from this PC's
  clock and sends nothing.
- **Web search**: your search goes to the SearXNG container on this PC, which passes it on, with no cookies
  or account, to the public search engines its settings turn on (`deploy/searxng/settings.yml`: DuckDuckGo,
  Yahoo, Yandex and SearXNG's other defaults, Google's programmable search among them). They see the search
  and your public IP address; Wikipedia, Wikidata and OpenStreetMap also see `SEARXNG_CONTACT_URL` from
  `deploy/searxng/.env`, which turns them on. Jarvis logs which engines answered each search, by name only. A search is never
  sent when it holds something shaped like a key, a token or a card number; once text from outside (a page,
  a search result, PC audio) is in the conversation, nor when it holds an e-mail address, a phone number, an
  address on your network, the details you set in `[owner]`, or 20 characters or more of a long-term memory
  word for word that your own words of the request don't hold ([ADR 0009](adr/0009-lookups-without-a-yes-and-searxng-idle.md)).
- **Web pages**: Jarvis opens pages only on public addresses. An address that you wrote, or that a search or a page showed in
  the same conversation, opens as it is, and so does one from a preview, a file or a command until text of the web comes in. One that Jarvis put together itself is refused when
  it holds something shaped like a key, a token, a password or a card number
  ([ADR 0009](adr/0009-lookups-without-a-yes-and-searxng-idle.md)). Your personal details are not looked for in an address or in
  what Jarvis types into a page's form: Jarvis is told to use them only when the conversation calls for it. The audit
  log keeps an address with a secret, and a key typed into a form, only as a length and a SHA-256. Jarvis checks the PC's own addresses and connected networks before
  opening a connection. If it cannot read that information, it refuses the connection. The site sees
  your IP address and a generic user agent. A web search also reads its first two results' pages ahead
  (`[research] read_ahead`, `0` turns it off), so those sites see a visit even when the page is not used.
  A search the model asks to read its first results (`read`) opens those pages whatever that setting says.
- **Pictures in the chat**: a picture search goes through SearXNG like a web search. A picture Jarvis shows
  is fetched from the site that holds it, which sees your IP address, and only when an image search or a
  read page in the same conversation offered it. The chat keeps the newest 50 shown pictures, 0600, in
  `~/.local/state/jarvis/chat-pictures/`; delete the folder to remove them.
- **Markdown pages**: `web_read` asks a site for Markdown first (`Accept: text/markdown, text/html;q=0.9,
  text/plain;q=0.8, application/json;q=0.5`). That header names no one and sends nothing about you; the site sees the same address,
  IP address and generic user agent as for any read, and a site that has Markdown gives it instead of HTML.
  Jarvis reads such a page's text as it is, and a page's structured data (JSON-LD, Next.js data) only
  as data, never running it.
- **The headless browser** (when agent-browser is installed; [ADR 0016](adr/0016-headless-browser.md)): it
  opens the same pages `web_read` may, and the links they show. Each site sees what any visit by Chrome shows
  it (your public IP address, the browser and what the page itself loads), and gets words only when Jarvis
  types them there, which it does without asking first. It carries none of your browsers' cookies or logins, uses a home folder of its
  own (never your Downloads), its own profile is deleted once it has ended, and it reaches nothing on this PC
  or your network. Where it is offered, a page `web_read` found no text on is also read once in a
  browser of the same kind that closes right after, so that site sees a Chrome visit too.
- **Reddit**: thread searches go through SearXNG the same way, with `site:reddit.com` added; the
  `arctic-shift.photon-reddit.com` archive gets the ids of the threads Jarvis reads, at most about two requests a
  second, and a thread read in the last 30 minutes is answered from memory without asking it again.
- **Downloads** (`media_download`): only from an address you wrote or said yourself in that request (never
  one in a page, a file, PC audio or a scheduled job). `yt-dlp` runs in a sandbox with no network of its own
  and none of your files, and reaches only public addresses on ports 80 and 443, through a proxy of the
  download's own. The site sees your public IP address and what `yt-dlp` sends, with none of your browsers'
  cookies or logins and none of your `yt-dlp` settings. The file goes into `~/Downloads`; the audit log
  holds the address like any tool call.
- **Watching a video** (`watch_video`): a link is fetched the same way as a download, at 720p, from an
  address you gave or a search listed, into a private folder that is removed when the call ends; a video
  file on the PC is read where it is, only within the folders Jarvis may read. FFmpeg reads it with no
  network at all. Its sound is transcribed on this PC by Voxtype, or on your own speech
  server. A request
  heard only in PC audio cannot start one without your grant. In the web chat, a signed-in profile can
  have the PC watch a link or a video in its own workspace the same way.
- **Pictures from the web** (`see_pictures`): the picture's site sees a request for it from your public IP
  address, as when a page is read; the picture is read on this PC and not kept.

Files Jarvis reads stay on the PC. Their text can go to the configured model. Nothing asks before an action
([ADR 0041](adr/0041-nothing-asks-before-an-action.md)), so while a file's text, or a shell command's output,
is in the conversation, a search or a place lookup the model makes could carry some of it to the search
engine or the weather service.

Pictures you attach in the chat, and picture files Jarvis reads with `read_file`, go to the configured model, shrunk; the conversation keeps only their names,
and, unless `privacy.transcripts` is off, the session transcript keeps each picture once, in its `pictures/` folder, for as long as it keeps the
session. The clipboard is read only when you press Ctrl+V in the chat.

No request names you, the PC or Jarvis. Set an operation to `deny` in `[boundaries.classes]` to keep it
from ever running.

## Removing it

- On the client, `jarvis forget --everything` immediately removes saved sessions,
  history and the audit log. See [CLI recovery](#cli-recovery).
- On the host, `jarvisctl forget --everything` deletes everything Jarvis kept about you in one go: the audit log, the
  conversations and the chat archive, the old host editor sessions, the session transcripts, the typed history and shown pictures, the output
  recordings, the wake clips, the voice library, the diagnostic log files, notes, reminders, the persona, the lists of what Jarvis did, your Spotify login
  (run `jarvisctl spotify-login` again) and what is in the model server's log, with every set-aside copy
  (`<file>.bad-<time>`) of these. A link among them is removed, and what it leads to stays; nothing is deleted
  behind a folder that is a link, which it says. It lists them, asks you to type
  `forget everything`, and is refused while the voice service or a `jarvisctl run`, a chat window, a request
  being answered (a `jarvisctl -p`) or the model server runs: stop them first with
  `jarvisctl stop`. It leaves your config, the model
  and voice files, Strata's key and the install, the files Jarvis made for you in its workspace, any ZIP you
  exported with `jarvisctl archive`, and the systemd journal.
- Disable the update timer with `jarvisctl update --auto off` and stop Jarvis before removing the
  installation. The default installer puts the checkout and model assets under
  `~/.local/state/jarvis/`, alongside the saved state. Remove only the folders you want to delete.
- The service log is in the systemd journal, which keeps and drops it by its own limits (`journald.conf`, see
  `man journald.conf`). There is no way to remove only Jarvis's lines from it.
- Remove Jarvis's access to your Spotify account on Spotify's account page, under apps.
- `jarvisctl stop` stops both services; the units are in `~/.config/systemd/user/`.
- `docker compose -f deploy/searxng/compose.yaml down` stops and removes the search container. While it runs
  it keeps engine caches in memory (`/tmp` in the container); they go with it.

## CLI release checks

For clients installed from Jarvis Web, `jarvis update` requests the release number
and checksums from the Web site built into the client. It downloads the executable
for your platform only when a newer build is available. These requests carry no
gateway token, folder or chat. Managed installations also check their signed
release feed when interactive chat starts. Source builds have no Web update
feed by default.

## Local document tools

The tester CLI processes supported PDF, Word and Excel files in the trusted
folder. These tools return counts or status to the model. The original file
stays local. Paths and values you type into chat or supply for creation and
editing are still part of the conversation. File inspection through other
tools can also expose content to the model. Pattern removal can miss values
or remove unrelated matches. It does not certify anonymity.
