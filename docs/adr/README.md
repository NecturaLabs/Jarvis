# Decisions

Each record states one consequential decision, the options weighed and why this one won. Copy
[template.md](template.md) for a new one. A record's decision text is not edited once accepted. A change to
it is either a new record that links back (`Supersedes` or `Amends`), or a dated section added at the end of
the record, `## Amendment (YYYY-MM-DD): what changed`, with the Status line saying it was amended. A status is
`proposed`, `accepted`, `rejected`, `deprecated` or `superseded`. `tools/check_docs.py` checks every record's
heading, status and date, its amendment headings, and that this table gives the status the record does.

| Record | Decision | Status |
|---|---|---|
| [0001](0001-own-agent-loop-on-strata.md) | Run Jarvis on its own single-agent loop over Strata's API | accepted |
| [0002](0002-typed-operation-policy.md) | Bound every action with typed operations and default deny | accepted; amended by 0041 |
| [0003](0003-pc-audio-is-not-the-owner.md) | Treat speech heard in PC audio as someone else's | accepted; amended 2026-12-02: a microphone request the speakers played is PC audio; amended by 0041; amended by 0044: the voice library keeps PC-audio requests on disk when on; amended by 0078 |
| [0004](0004-model-free-path-for-plain-commands.md) | Answer plain commands without the model | accepted; no new shortcuts since 0013 |
| [0005](0005-local-only.md) | Run entirely on this PC, with no hosted backend | accepted; amended by 0061 |
| [0006](0006-gpl-licence.md) | Publish Jarvis under GPL-3.0-or-later | accepted |
| [0007](0007-outside-services-for-answers.md) | Reach SearXNG's engines, Open-Meteo and Arctic Shift to answer questions | accepted; amended by 0053 |
| [0008](0008-speak-while-writing-and-barge-in.md) | Speak a reply while the model writes it, and let the owner speak over Jarvis | accepted; amended 2026-12-03: no confirmation hand-off, a wake held while Jarvis works; words said over Jarvis steer the request; the first sound sooner; amended by 0056; amended by 0078: the voice service no longer listens to PC audio |
| [0009](0009-lookups-without-a-yes-and-searxng-idle.md) | Settle ADR 0007's open points: read-only lookups need no yes after web text, and SearXNG keeps running while idle | accepted; amended by 0041; amended 2026-12-08: a search may not carry a secret, or private details after outside text; amended 2026-12-23: nor may an address the model put together carry a secret |
| [0010](0010-azure-keyword-wake-word.md) | Offer an Azure custom keyword model as a second wake word, run offline in its own process | accepted |
| [0011](0011-reminders-and-scheduled-requests.md) | Keep reminders and scheduled requests in Jarvis's own jobs file, said by the voice service; a scheduled request runs as the owner's own | accepted; amended 2026-12-23: what a service left is told of by the next; the same rules in Rust |
| [0012](0012-lower-wake-score-while-speaking.md) | Hold the wake word to a lower score while Jarvis speaks | accepted |
| [0013](0013-free-speech-no-new-shortcuts.md) | Understand free speech with typed tools; add no new shortcuts | accepted |
| [0014](0014-model-raises-its-own-thinking.md) | Let the model raise its own thinking within a request | accepted |
| [0015](0015-listen-to-pc-audio.md) | Listen to PC audio for the owner through the wake-word watcher's frames, kept in memory only | accepted; amended 2026-12-02: a 10 s ring for the echo check; amended by 0078: the voice service no longer listens to PC audio |
| [0016](0016-headless-browser.md) | Give Jarvis a headless browser, fenced by a local proxy and a yes for every click and typing | accepted, amended by 0033; amended by 0041; amended by 0053; amended 2026-12-08 and 2026-12-09: `web_read` reads a page with no text or a 403 in the browser, amended 2026-12-14 for Web preview verification; amended 2026-12-23: a password may be typed in a preview, or where the owner wrote it |
| [0017](0017-coding-mode.md) | A coding mode with its own model on the one model server, switched by the owner or by the model with a typed tool | accepted; amended by 0051 (the web chat switches per chat) and 0052 (long runs) |
| [0018](0018-sing-a-song-the-model-writes.md) | Sing a song the model writes as notes, with a speaking-voice singer and an optional GPU one | accepted; amended 2026-12-03: the chat sings through the voice service; amended 2026-12-08: SoulX-Singer is the singer |
| [0019](0019-install-and-update.md) | Install and update Jarvis from a release branch | accepted; amended 2026-12-03: uninstall removes what install and setup recorded; amended 2026-12-22: updates follow `dev`, and uninstall deletes no settings, data or models; amended by 0077 |
| [0020](0020-model-on-another-machine.md) | Optionally serve Strata on another machine owned by the user, with the Jarvis client on the PC it controls | accepted; amended by 0061 |
| [0021](0021-screen-watch.md) | Watch a window or the screen and say when something shows up, with one check by the same model that runs no call | accepted |
| [0022](0022-tool-router.md) | Let the model route itself through tool groups, off by default until measured | accepted; follow-up (2026-12-01): any future routing keeps every schema in the prompt and restricts the choice at decode time |
| [0023](0023-acp-front-end.md) | Serve Jarvis to coding apps over the Agent Client Protocol; consent stays Jarvis's own | superseded by 0088 |
| [0024](0024-owner-skills.md) | Read the owner's own skills from Jarvis's config folder | accepted |
| [0025](0025-workspace-folder.md) | Give Jarvis a workspace folder it can always write in, where a new file needs no yes | accepted; amended by 0041 |
| [0026](0026-ask-the-owner-never-consent.md) | Let the model put a choice to the owner in the chat, with a timer; an answer is never consent | accepted; amended by 0041; amended 2026-12-03: a marked question's answer carries the mark; amended 2026-12-22: `ask_owner` is gone |
| [0027](0027-skill-plugins.md) | Use only the skills of plugins from Claude Code-format marketplaces, kept at their newest commit | accepted |
| [0028](0028-voice-and-chat-as-two-channels.md) | Voice and chat as two cooperating channels: a spoken request is its own, and a typed tool hands the owner's words to the open chat | superseded by 0062 |
| [0029](0029-refuse-a-load-that-does-not-fit.md) | Refuse to start or load the model when the memory available would be left below a margin | accepted |
| [0030](0030-one-conversation-across-voice-and-chat.md) | One conversation across voice and chat, each answered the way it was asked (amends 0028) | superseded by 0062 |
| [0031](0031-pc-audio-authority.md) | Grant the monitored PC-audio sources tool access until revoked by microphone (amends 0003) | accepted, amended by 0033; amended by 0041; amended 2026-12-03: playlist changes have their own switch; amended by 0043: in the sandbox, a contained operation needs no grant; amended by 0078; amended 2026-12-23: only a window known to be its own |
| [0032](0032-jarvis-keeps-strata-current.md) | Jarvis keeps the local Strata current and removes its old versions (amends 0019) | accepted; amended 2026-12-23: a version with a model of the user in it stays |
| [0033](0033-serious-actions-and-coding-commands.md) | Serious actions always need the owner's yes; bypass skips every other question; a sandboxed shell for coding work and power changes (amends 0002, 0016, 0031) | accepted; amended 2026-12-02: Jarvis's own command is serious unless it only reports; amended 2026-12-03: a `jarvis` file outside a `bin` folder counts after a wrapper; amended 2026-12-03: a brace expansion is unreadable and more package runners start a command; amended by 0041; amended 2026-12-03: a serious call over other audio, with PC audio not listened to, is refused; amended by 0056 |
| [0034](0034-configurable-persona.md) | A configurable AI-assistant persona: name, personality, traits and form of address in `[persona]` | accepted |
| [0035](0035-one-session-for-voice-and-chat.md) | One session for voice and chat: one conversation file both keep, speech like dictation into the chat, no idle reset (supersedes the sharing of 0030) | superseded by 0062 |
| [0036](0036-session-transcripts.md) | Session transcripts kept whole, as Claude Code keeps them, and searchable by Jarvis | accepted; amended 2026-12-01: one session per request, no PC audio kept, tokens masked, owner-only search; amended by 0044: PC-audio requests are kept in the voice library; amended 2026-12-03: PC-audio requests are kept in the transcripts, marked, read back as outside data |
| [0037](0037-memory-across-sessions.md) | Memory across sessions: a list of earlier sessions, then search (claude-mem not used as is) | accepted; amended 2026-12-01: owner's own requests and words only, fixed for a conversation; one session's exchanges by its tag; amended 2026-12-24: the list is a look-up and in no prompt; amended by 0040 |
| [0038](0038-keep-wake-clips.md) | Keep the audio of microphone wakes, off by default, to retrain the wake word before any threshold change | accepted; amended 2026-12-03: the tries that fell short of the score are kept too; amended by 0044: whole requests are kept in the voice library; amended by 0078: the voice service no longer listens to PC audio |
| [0044](0044-voice-library.md) | Keep every request said to Jarvis, microphone and PC audio, off by default, as a training library (amends 0003, 0036, 0038) | accepted; amended 2026-12-03: two recordings per activation, only an activation keyword records; amended by 0078: the voice service no longer listens to PC audio |
| [0039](0039-owner-details-in-config.md) | The owner's details (`[owner]`) are settings in their own config file, which Jarvis changes when the owner asks (`set_owner_details`) | accepted |
| [0040](0040-long-term-memory.md) | Long-term memory is Jarvis's own searchable store of facts the owner asked to keep, recalled with each request; claude-mem's observer and embeddings are not used (amends 0037) | accepted; amended 2026-12-02: folder and opened file checked at every call; amended 2026-12-03: 100,000 memories, a bounded read of the index; amended 2026-12-07: a lasting fact told in passing is kept unasked |
| [0041](0041-nothing-asks-before-an-action.md) | Nothing asks before an action: a tool is on or off, and the refusals that never asked stay (amends 0002, 0003, 0009, 0016, 0023, 0025, 0026, 0031, 0033) | accepted; amended 2026-12-03: a serious call over other audio is refused when PC audio is not listened to; amended by 0042: a side effect that outside text steered is refused; amended by 0056; amended by 0061 |
| [0042](0042-outside-text-steers-no-side-effect.md) | Refuse a side effect that outside text steered: a target the owner did not say, and an effect the owner did not ask for first (amends 0041) | accepted; amended 2026-12-03: after outside text, a request set for later runs only in the owner's words, and an effect the owner said runs; amended 2026-12-09: the window close, the process stop and the web chat's Bash no longer count text only remembered from earlier turns; amended by 0056. Amended 2026-12-15 for CLI command output. Amended 2026-12-15 for local command sources. · amended by 0066 and 0067 |
| [0043](0043-sandbox-environment.md) | A sandbox environment beside live, where PC audio may use what cannot touch the PC (amends 0031) | accepted; amended 2026-12-03: a persona set from PC audio in the sandbox; amended by 0056; amended by 0078: the voice service no longer listens to PC audio; amended 2026-12-24: no list of sessions in a prompt |
| [0045](0045-model-narrates-its-research.md) | The model narrates its research in a look-up's own `progress` argument, said while the look-up runs, and asks for a thorough look with `depth`, whose ceilings stay in code | accepted; amended by 0052 (long runs) |
| [0046](0046-browser-chat-profiles.md) | Isolated profiles for browser chat on the existing Strata model | accepted; amended by 0052 (long runs) |
| [0047](0047-browser-chat-google-login.md) | Link Discord and Google sign-ins to one browser profile | accepted |
| [0048](0048-webchat-transport-and-egress.md) | Use HTTP/3 and TLS for web chat, with checked public egress from profile tools | accepted; amended by 0070 |
| [0049](0049-webchat-shows-steps-in-full.md) | The web chat shows each step of a reply in full: its call, its result and the thinking | accepted |
| [0050](0050-webchat-markdown-and-math-libraries.md) | Parse web chat replies with markdown-it and typeset their math with KaTeX | accepted |
| [0051](0051-webchat-switches-coding-mode-itself.md) | The web chat has no Coding switch; Jarvis moves each chat into coding mode and back itself (amends 0017) | proposed · amended by 0066 |
| [0052](0052-long-runs.md) | Long runs: time is the ceiling, the run compacts and goes on, and the model is shared per call (amends 0017, 0045, 0046) | proposed, amended 2026-12-14 for Web restart checks |
| [0053](0053-any-web-address-may-be-read.md) | Any public web address may be read or opened, not only one a search returned or the owner wrote (amends 0007, 0016) | accepted; amended 2026-12-09 |
| [0054](0054-open-steam-games.md) | Open a Steam game by its name, read from Steam's own library files | accepted |
| [0055](0055-webchat-queue-on-the-server.md) | The web chat's queue is the server's, kept per chat beside the run it waits on (amends 0052) | accepted |
| [0056](0056-no-refusal-without-an-echo-check.md) | A microphone request is the owner's when no echo check can run: nothing is refused for other audio playing (amends 0008, 0033, 0041, 0042, 0043) | accepted; amended by 0078: the voice service no longer listens to PC audio |
| [0057](0057-speech-server.md) | Speech to text may run on another machine of the owner's, so this PC's graphics card stays the model's (amends 0005, 0020) | accepted; amended 2026-12-10: `large-v3` with beam search, long recordings in parts; 2026-12-22: no fallback to this PC |
| [0058](0058-webchat-live-speech.md) | The web chat hears speech while it is said, and its wake word runs in the browser (amends 0046) | accepted; amended by 0062 |
| [0059](0059-clean-speech-and-clone-voices.md) | Turn noise down before transcribing, and make voices only with a maintainer's tool | accepted; amended 2026-12-11 (web chat); amended 2026-12-13 (owner-configured local BlueTTS voices) |
| [0060](0060-pockettts-local-voices.md) | Add Pocket TTS as a local CPU voice engine for smooth English clones | proposed |
| [0061](0061-testers-run-jarvis-on-their-own-computer.md) | Testers run Jarvis on their own computer and borrow only the owner's model, through a signed-in gateway with usage limits (amends 0005, 0020, 0041) | accepted; amended by 0062 |
| [0062](0062-cli-split-inline-tui-and-server-side-wake.md) | Split the user CLI (`jarvis`) from the owner host (`jarvisctl`), replace Textual chat with an inline TUI, and keep wake models on the server (supersedes 0028, 0030, 0035; amends 0058, 0061) | accepted; amended 2026-12-14. Amended 2026-12-15 for CLI access across local drives. Amended by 0078. |
| [0063](0063-stage-cli-updates.md) | Stage CLI updates before switching launches | proposed |
| [0064](0064-cli-model-websocket.md) | Reuse an authenticated WebSocket for Python CLI and ACP model steps | proposed |
| [0065](0065-native-client.md) | Ship the terminal client as a native application, in place of the Python client | accepted; amended 2026-12-22 |
| [0066](0066-web-workspace.md) | One Web workspace and verified site releases (amends 0042 and 0051) | proposed · amended by 0067 |
| [0067](0067-the-workspace-is-the-limit.md) | The workspace is the limit in Jarvis Web (amends 0042 and 0066) | accepted |
| [0068](0068-one-contract-folder.md) | Write what Rust, Python and the web page share once, in `contracts/` | accepted |
| [0069](0069-one-speech-process.md) | Load the speech models once, in a process that voice and web share | accepted |
| [0070](0070-the-web-server-moves-to-rust.md) | Move the web server to Rust one group of addresses at a time, behind a program that holds the address (amends 0048) | accepted; amended by 0077 |
| [0071](0071-the-engine-is-a-process.md) | The engine runs as a process that asks for everything it cannot do itself | proposed |
| [0072](0072-the-web-tools-move-to-rust.md) | Move the web tools to Rust as a library, behind a program that Python asks | accepted |
| [0073](0073-jarvis-web-on-the-rust-engine.md) | Answer Jarvis Web with the Rust engine (amends 0048) | accepted |
| [0074](0074-one-log-format-for-every-program.md) | One log format for every program, without anybody's words | accepted |
| [0075](0075-spotify-moves-to-rust.md) | Run each Spotify operation whole in Rust, on the login Python also uses | accepted |
| [0076](0076-videos-move-to-rust.md) | Download and watch videos in Rust, with the sandbox and its proxy | accepted |
| [0077](0077-builds-of-the-rust-programs.md) | Bring built Rust programs with an update, found by their sources and checked (amends 0070 and 0019) | accepted |
| [0078](0078-callers-talk-to-the-terminal-client.md) | Let the people in a call talk to Jarvis through a fixed mode of the terminal client (amends 0003, 0031, 0062) | accepted; amended 2026-12-23: PC audio left the voice service |
| [0079](0079-two-uses-the-web-is-refused-for.md) | Refuse the web for two uses, judged by the model before a request leaves the server | proposed |
| [0080](0080-the-pc-tools-move-to-rust.md) | Use the PC from Rust, with the rules that guard it first | accepted |
| [0081](0081-one-definition-of-the-settings.md) | Write what each setting may be once, and read it in Rust | proposed |
| [0082](0082-install-and-update-from-rust.md) | Install, update and remove Jarvis from Rust, and never start what was stopped | proposed |
| [0084](0084-one-store-for-long-term-memory.md) | Keep long-term memory in one Rust store that Python asks through `jarvis-tools` (amends 0040) | accepted; amended 2026-12-23: notes, style and details follow the same setting |
| [0085](0085-artifacts-are-filled-templates.md) | Build every report and plan from our template, and make every other page a Site (amends 0061, 0070) | proposed |
| [0086](0086-the-gate-moves-to-rust.md) | Decide in Rust whether a tool call may run, held to the same cases as Python | proposed |
| [0087](0087-a-small-process-reads-pages.md) | Read pages and drive the browser in a small process of Jarvis Web | proposed |
| [0088](0088-the-terminal-client-is-the-only-acp-front.md) | Serve coding apps from the terminal client alone, and remove `jarvisctl acp` (supersedes 0023) | accepted |
| [0089](0089-a-spoken-request-is-worked-out-in-rust.md) | Work out a spoken request in Rust, beside Python's microphone and voice | proposed |
| [0090](0090-commands-run-beside-the-chat.md) | Let commands run beside the chat, and let their end begin a turn | accepted |
| [0091](0091-commands-run-beside-a-web-chat.md) | Keep the engine of a Web chat while its commands run, and let their end begin a turn (extends 0090) | accepted |
| [0092](0092-only-going-public-is-asked-about-on-web.md) | Ask about nothing in Jarvis Web but what others will see (amends 0067) | accepted |
| [0093](0093-files-are-looked-at-before-they-are-kept.md) | Look at an uploaded file in a sandbox, and keep no programs | accepted |
| [0094](0094-one-set-of-tools-names-and-guides.md) | Give Jarvis Web and the terminal client the same names, guides and core rules (amends 0024 and 0040 for Web) | accepted |
| [0095](0095-a-look-at-what-a-workspace-builds.md) | Judge beside the work whether a Web request builds malicious software (extends 0079) | accepted, switched off until measured |
| [0096](0096-an-app-is-looked-at-through-its-own-socket.md) | Look at a served app through a socket of its own command | accepted |
