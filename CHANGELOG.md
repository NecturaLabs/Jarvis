# Changelog

Notable changes to Jarvis, in the [Keep a Changelog](https://keepachangelog.com/en/1.1.0/) format.
Jarvis has no tagged releases yet; everything below is unreleased. Once releases start, this project follows
[Semantic Versioning](https://semver.org/spec/v2.0.0.html).

## [Unreleased]

### Added

- In the terminal client commands can run in the background, for hours: servers, watchers, long builds, and any command
  that is not over in time, which was stopped before. Jarvis can look at the output, wait, stop it or be told of lines
  that matter. When one ends after an answer, Jarvis goes on by itself. `/tasks` lists them, Ctrl+B sends the running
  command there, and the status shows the newest line of a command
  ([ADR 0090](docs/adr/0090-commands-run-beside-the-chat.md)). This replaces the sandboxed background run of Python unit
  tests; `background_checks` under `[client]` has no effect any more.
- In Jarvis Web commands can go on beside a chat, too: a long build or job, for up to 4 hours, or 1 hour for a tester.
  When one ends, Jarvis goes on by itself, also with the page closed, and the chat shows what began that reply. What you send goes
  first. The page lists what runs, with its newest line and a button to stop it, and says which commands a restart
  cut. After 20 such replies in a row Jarvis waits for you
  ([ADR 0091](docs/adr/0091-commands-run-beside-a-web-chat.md)).
  What a command prints never counts as your words, whoever asks what you allowed. Its end begins a reply also with a memory or
  an offline site beside it and after a restart, and several ends at once are all told with their last lines. Up to 20 commands run
  at a time. Signing out leaves them running.
- In Jarvis Web Jarvis can open an app that needs its server in its private browser, click through it and fix what it finds. The browser reaches that
  server alone, inside the sandbox of your chat ([ADR 0096](docs/adr/0096-an-app-is-looked-at-through-its-own-socket.md)).
- Jarvis Web reads the guides of the terminal client: starting a project, tests, databases, games, linting, documentation
  and repairs come to those about design and security. A project's own `.jarvis/AGENTS.md` comes with the first of
  its files that a request reads or writes, as notes and not as your words
  ([ADR 0094](docs/adr/0094-one-set-of-tools-names-and-guides.md)). What you want to keep, send or show to others becomes a
  report again, and Jarvis knows better which tools find pictures, manage your sites and save artifacts.
- Jarvis Web judges what a request writes and runs in a workspace, and ends one that builds malicious software. The work goes on
  meanwhile, and it never looks at the owner's. `jarvisctl webchat filter malware off` switches it off
  ([ADR 0095](docs/adr/0095-a-look-at-what-a-workspace-builds.md)).
- The terminal client has a guide for work with databases: the schema and the project's docs first, then small exact
  queries.
- In the terminal client Jarvis can copy a file of any kind, up to 50 MB, from your computer to your files in Jarvis Web or
  back, and rename a file there. A copy never replaces a file, and keys and logins stay on your computer. Your server has to
  be updated as well.
- Reports and plans draw Mermaid flowcharts and sequence diagrams, in light and dark. Their text stands below each
  drawing. Other kinds, and a diagram that cannot be drawn whole, stay text under the name of their kind.
- In the terminal client Jarvis can read and change a long report or plan section by section. The list of remote
  documents says which pages are reports or plans, once your server is updated as well.
- Jarvis opens any public web address, in the terminal client, in Jarvis Web and by voice. It refused one with a long code in it, such as a
  gist's, unless you or a page had given it letter for letter ([ADR 0009](docs/adr/0009-lookups-without-a-yes-and-searxng-idle.md)).
- After an interrupted request, the terminal client and Jarvis Web run a command again that had worked before. They refused it as "Already
  recorded", blocked every other command and ended the request. A command that would need a password typed in no longer ends the request
  either, and one runs also when Jarvis cannot save its own record of it.
- A command that ran in the background can be started again, such as a server after a change. The notice of its end quotes it, which
  counted as text from outside: the command was refused, and every other one for the rest of the request.
- An answer after a command that went to the background is no longer doubted. It was sent back twice, so Jarvis did work again, and then
  said that some actions had failed.
- A typed answer stands as Jarvis wrote it, in the terminal client and in Jarvis Web. A check of its words took true reports for claims
  that nothing showed, such as "Verified:" before the result of a check that ran. It sent them back twice, which cost steps and made them
  vague, and then added a note that some actions had failed. Spoken answers are still checked. A typed one is sent back once when it says
  that something was done and nothing ran at all, or nobody knows how it ended.
- In the terminal client Jarvis is asked to lint code only in a project that has a linter set up. For a single script it used to fetch lint
  rules from the internet and try to install a linter, and then wrote its answer a second time.
- In the terminal client Jarvis can look at the same thing again and run the same command again. A second look at a folder, or a test
  run once more without a change, was refused as a duplicate. A command that gives the same result over and over still ends the work.
- Jarvis changes a passage that it knows to the letter without reading the file again, such as one it saw in the output of a command.
  Writing what a file holds already is no failure any more.
- Jarvis reads code with its angle brackets as they are. They came as `&lt;` and `&gt;`, which it copied into edits that then failed.
  Only what could end the quoted text or pass for a part of the chat is still changed.
- An edit that sends the whole new file along with the passage to change is carried out, where it was refused or put the file into itself.
  One that leaves nothing of a line says so to Jarvis. It once replaced an entry of a list when it meant to add one, and reported
  that it had added it.
- Results in the terminal client carry shorter notes. A long revision number stood under each file, list and search, and under each
  command that its exit code verifies little and that no file changed. That note once made Jarvis write a file a second time.
- In the terminal client a command that Jarvis starts in the background shows its first words at once, or that it failed. Waiting for a
  line, such as that a server listens, ends when the line comes. Jarvis used to wait on for seconds and was then told of the line again.
- One look at a small project in the terminal client also lists the files in its folders. A search takes a pattern given in the wrong
  field, where the call was refused.
- Jarvis no longer saves a wish that you never had. It once noted by itself that the user wants compliments, for every later chat. A
  note now has to share a word with what you wrote in the chat.
- In the terminal client Jarvis reads its guides beside its first look at the files, not in a step of their own, makes several edits
  and the test for them in one step, and may run tests to find a cause. It is shown its task list after eight steps of work, no longer
  after two, and is not told to doubt a search that finds nothing once it changed a file.
- Several parts that a spec has settled are built side by side: all their tests, one run, all their code, one run. The guide for tests
  had Jarvis take them one by one, four steps each.
- After larger work Jarvis is no longer sent back to audit it before it answers, in the terminal client and in Jarvis Web. In eight
  recorded cases it found nothing, spent up to seven steps on it, and once took its own fix out of the files and wrote it again.
- In the terminal client a check such as `cat notes/*.md` or `cd web && npm test` works at the first try. It ran without a shell, so it
  found no such file or program. A file that a command printed whole can be replaced without reading it again.
- Jarvis no longer ends a request with what it is about to do. When the model wrote a call as text after a sentence, the call was cut
  out and the sentence passed for the answer. A search that asks for more than three lines around a match shows three, where it was refused.
- Up to 20 commands run in the background at once in the terminal client, no longer 3. A longer wait than can be waited is cut to the
  longest, where the command was refused before.
- In Jarvis Web you can attach files of any kind but programs to a message, up to 10 of 50 MB each, and upload them in Files, by button,
  by drop or by paste, also while a request runs. Each shows its progress and can be cancelled. A file you sent opens from the chat. Each
  is checked by its content in a sandbox of its own. A zip or tar is kept without the programs in it, and you are told which. The terminal
  client gets no program from your workspace either, and the page asks before it downloads one (ADR 0093).
- A picture sent in Jarvis Web is decoded in that sandbox, no longer in the server's own process.
- Jarvis Web starts with its Rust program instead of Python. The program reads the settings, makes the files of
  accounts, trusts the certificate authorities of your system, deletes pictures and recordings that nobody sent and
  compresses quiet chats. Without a usable program Jarvis Web does not start: `jarvisctl webchat serve` and
  `jarvisctl doctor` name the cause and the repair. `spotify = "python"` under `[tools]` changes nothing there any more.
- The Rust program of Jarvis Web, `jarvis-web`, now runs the engine of a request itself. Requests, limits and records are
  as before. A download that is stopped is told as it ended: saved, not saved or unknown. After a restart the reply says
  whether the change of a site it was about to make was left out, or that nobody knows.
- `jarvisctl` notices when its Rust program was damaged on the drive. It then starts nothing, names the command that
  repairs it and ends with 127, and systemd does not start the services again for that. Jarvis's other Rust
  programs are compared before they start, too, and `jarvisctl doctor` names a damaged one with its repair.
- `install.sh --programs` repairs the Rust programs of an installed Jarvis, also when neither they nor Python work. It
  uses the build that is on the PC, else the published one once it is checked, else Cargo. A new install gets its
  programs the same way, before `setup`, so that `setup` no longer needs Python.
- `jarvis --pc-audio` lets the people in a call talk to Jarvis, on Linux with PipeWire. They ask by voice after
  "Hey Jarvis" and hear the answers through your shared screen. They can chat, look things up and control what Spotify plays;
  everything else is refused in code. It is off until `[pc_audio]` in the client's settings has `enabled = true` and names the
  apps to hear ([ADR 0078](docs/adr/0078-callers-talk-to-the-terminal-client.md)). While `jarvis --pc-audio` runs,
  the voice service on the same PC drops a request that is what your speakers played.
- `jarvisctl webchat maintenance --state-dir DIR on` closes Jarvis Web to everyone but its owners while you work on it.
  The page and the terminal client say that Jarvis is under maintenance; `off` opens it again.
- Every program of Jarvis now logs in one format, with a name for each event and one ID for a request in all of
  them. `jarvisctl logs --request ID` shows what happened to a request from start to end, `--follow` goes on
  with new records, and `--program` and `--account` narrow them. Log files are kept for 7 days instead of 3
  and take 500 MB at most (`logging.keep_days`, `logging.max_total_mb`). An error is logged without its
  message, which may repeat what was asked, and the voice service no longer logs what it heard.
  The log files that Jarvis Web's agents wrote in each account's own folder are deleted after the same time.
- Jarvis Web and the terminal client refuse their users two uses of the web: sexual content involving minors, and planning
  violence or terrorism. The served model judges each search, address, download and site that a command contacts with
  the user's words before anything leaves your server. News, history, prevention, help, fiction and games stay
  allowed, and so does what is unclear; what is refused is looked at a second time first, and a plan to hurt
  people counts also when it is told without a violent word. Your own requests are not judged.
  `jarvisctl webchat filter` lists both and switches the one about violence off or on; the one about minors is always on.
  The terms of use say so, and everyone must accept them again.
- When Jarvis looks through your earlier chats in Jarvis Web, it leaves out the one you are in.
- When a reply fails, Jarvis Web shows a short reference, by which `jarvisctl logs --request` finds what happened.
- The voice service and Jarvis Web share one copy of the speech models: `jarvis-speech.service` holds the voices, the
  noise removal and the web's listening models. Setup and every update install it, and it runs only while the voice
  service or Jarvis Web does. `audio.speech_process` is gone and can be deleted from your settings. `jarvisctl doctor` says
  when the service does not answer ([ADR 0069](docs/adr/0069-one-speech-process.md)).
- A Rust program, `jarvis-tools`, answers the time and weather and makes the requests for web search, pages and
  Reddit, also for the research the terminal client asks your server for.
- `jarvis-tools` can also work out the whole answers of web searches, pages, pictures and Reddit threads, in the same
  words as before.
- `jarvis-tools` also does everything Jarvis does on Spotify, for you and for the accounts connected to your
  server. It shares the saved login with Python, and neither loses it when both renew it at once. Python does it all
  without the program, and always with `spotify = "python"` under `[tools]`.
- `jarvis-tools` also downloads and watches videos, in the same sandbox as before, for you and for Jarvis Web's
  accounts.
- `jarvis-tools` now does nearly everything Jarvis does on your PC, as the points below say.
  The voice service takes about 2 MB more memory of its own
  when idle and about 6 MB more once most groups were used.
- `jarvis-tools` answers spoken requests. Python keeps the microphone, the voice and the sounds. Without a usable program
  Jarvis says that it cannot work on requests, and `jarvisctl doctor` names the repair
  ([ADR 0089](docs/adr/0089-a-spoken-request-is-worked-out-in-rust.md)).
- A scheduled request that falls due after you chose another profile is listed as failed, no longer as completed: it is
  not carried out.
- `jarvis-tools` keeps your reminders and scheduled requests, in the same file as before.
- An answer of `jarvis-tools` that Jarvis cannot read ends only the call it belongs to. The others go on. When that
  call was to change something, Jarvis says that it may or may not have been done, and does not do it again.
- `jarvis-tools` lists, reads, searches and writes your files, within the same folders and with the same files kept
  shut.
- `jarvis-tools` lists, changes and closes the open windows, takes screenshots, finds and opens your programs,
  Steam games and web pages, and changes the PC's volume, media players and power.
- `jarvis-tools` lists your running programs and stops the one you mean, tells how your PC is doing and looks at what
  you have Jarvis watch. A graphics driver or disk that hangs then costs a few seconds and its own figures.
- `jarvis-tools` also tells how healthy your drives are, as they say themselves: how much of their life is used, spare
  blocks, bad sectors or media errors, temperature, hours and what was written. Ask how the PC is doing and a drive is named
  only when it warns: it says it is failing, has a figure at its maker's limit, has errors, runs out of spare blocks or has
  used 90% of its life. Figures older than an hour come with their age. UDisks
  gives the figures; Jarvis reads them without extra rights and tests no drive.
- The terminal client can tell how healthy your drives are, on Linux, Windows and macOS and without administrator
  rights: how much of their life is used, spare blocks, errors and temperature. What a drive or the system does not tell
  is said to be unknown. Jarvis Web and people in a call do not get this tool, `disk_health`.
- `jarvis-tools` reads the guides Jarvis works by: its own, yours, those of the plugins you enabled and Omarchy's.
- `jarvis-tools` can also switch the model and the profile when Jarvis does it for you, by the same rules and under the
  same locks.
- `jarvis-tools` says what Jarvis is and how it is set up, and reads its own settings files for the model. The value of a
  setting whose name Jarvis does not know, such as a misspelt one, is left out.
- `jarvis-tools` runs the shell commands you say and those in a project folder, also the ones that go on in the
  background, with the same limits and the same sandbox.
- `jarvis-tools` makes, changes and redacts the PDF, Word and Excel files of Jarvis Web's accounts, with the code
  the terminal client has.
- `jarvis-tools` keeps, finds and forgets long-term memories and answers the memory tools, in the same file and
  with the same answers. The Memories page of Jarvis Web uses it
  too. Before its first
  change it leaves a private copy of the file, which goes with the first memory you correct or forget, or after 30
  days. A request waits at most a quarter of a second for its memories.
- `jarvis-tools` also finds what was said in earlier sessions and reads one back
  (`search_transcripts`), with the same answers as Python. It looks only in Jarvis's own folders, reads no link,
  answers only the user's own request and gives up after 20 seconds.
- `jarvis-tools` changes the notes you ask Jarvis to keep, in the same file and with the same answers. A change whose
  request you stop before it is made is not made.
- `jarvis-tools` also changes how Jarvis talks and your details, in the same files and with the
  same answers. A style and a language set at the same moment are now both kept, in Python too.
- `jarvis-tools` works out sums, with the calculator the terminal client has.
- A Rust program, `jarvis-web`, holds Jarvis Web's address. It serves the page's files and the public
  status, signs people and computers in and out, and answers for settings, devices, usage, saved chats, workspace files
  (the terminal client's requests for them, too), saved and shared artifacts, hosted sites and the owner's pages. It
  shows the hosted pages themselves, and makes a site and its releases from a folder of the workspace; one asked for
  in a chat is still made in Python. It passes the terminal client's model
  calls to the model server, on the same PC or on your network, also those over the client's
  WebSocket: there the next call starts at once after one is cancelled, even when the model had not said a word. It
  listens to the page and to the client, reads replies aloud and gives the samples of voices, while the speech models
  stay in Python. A recording is not kept when its page has left before its words came, and an account may have three
  replies or samples spoken at once. It decides what the client may
  look up on the web and on Reddit, which Python then does, and a look-up ends once its client is gone. With the
  model server off, a look-up that must be checked first is refused at once. It answers for an account's
  profile and memories, checks the pictures people attach, and answers Diagnostics. It signs accounts in at Spotify
  and does what the client asks of it there. It
  takes messages in, keeps the line, the queues and the events of each request, and goes on with them after a
  restart, with the pictures' names and what the memory held on it. A stop that arrives before its message now holds
  over a restart, too. Queued messages and words you add to a
  request outlast a crash of the program, and a request that a restart cut goes on before a new message does. When one of the two servers
  hangs, a request that needs it ends after half a minute and your next message can go out. The
  Python server still makes the replies.
- `jarvisctl update --apply` brings these Rust programs, so an install needs no compiler. It downloads the build for
  x64 Linux and uses it only if its SHA-256 and GitHub's attestation are right, which needs `gh`
  (`sudo pacman -S github-cli`). Without a usable build it uses Cargo, and without Cargo it refuses the update and
  leaves the checkout as it is. A rollback brings back the programs of before. A program built from other
  sources than the checkout has now is not used, and the log says why. `jarvisctl doctor` names a program that is
  missing and fails when one cannot be used.
- The Rust engine answers the requests in Jarvis Web, with the same tools and the limits you set under `[chat]`.
  Without a usable engine Jarvis Web says that it is under maintenance,
  `jarvisctl doctor` fails and the log says why.
- Jarvis Web's program, `jarvis-web`, now also runs the tools of a request: web look-ups, the browser, documents, artifacts,
  sites, memories and Spotify. Python only reads pages for it.
- The Rust engine also works out your own requests, spoken and typed. An update that would leave Jarvis without
  one goes back.
- Jarvis finds more in the terminal client without a command: files by name (`*.py`), regular expressions, exact case,
  the lines around a match, and how often each file matches. A search also reads files of up to 2 MB, not 256 KB, and
  says how many larger ones it passed over. A listing can be limited by name, shows links, and tells on request when each
  file changed.
- In the terminal client Jarvis reads, searches and changes UTF-16 files that begin with a byte order mark, and every
  file keeps its encoding. Text in another encoding can be read but not changed.
- After many large edits in one session, the oldest texts kept for undo now go first. Before, Jarvis stopped editing.
- The interactive CLI shows each tool call with its command, file or address and
  the start of the result. Edits show the changed lines. Ctrl+O shows the rest. Words
  Jarvis writes between calls now appear, and the task list stays under the
  progress line. Long commands fold to two lines and project paths are relative.
- The CLI keeps a task list with the reply it belongs to and brings an unfinished one back with the next
  request. It reminds Jarvis to update a list it has left unchanged.
- `/config` in the CLI has a **Number format** setting: `1,234.5`, `1.234,5` or `1234.5`. Token counts are written
  in full with separators.
- The CLI renames a chat when its topic changes. A name you chose stays.
- `!` in the CLI's message box turns on a visible shell mode. Jarvis comments on the command's output and
  can use it in later requests. A command sent while Jarvis works runs after the reply.
- The CLI has a guide for building games, covering their look, feel, controls and what to check by playing.
- The CLI has guides for setting up projects and for testing. It works test first, follows the project's own
  conventions, and removes the scratch files, unused scaffolding and packages it added. It is told to leave
  files it did not make and to mention them.
- The CLI lints the code it writes. A project it starts gets the public NecturaLabs lint standard. Changed code
  that has not passed a linter goes back to Jarvis before it answers, and larger work gets one self-audit.
- A question at the end of a CLI report opens the selection menu. Before, the whole reply had to be the question.
  Jarvis asks this way when a decision comes up during the work, and says why it recommends the first choice.
- The CLI answers the time from the computer's clock and the weather from Open-Meteo, without a web search.
- The CLI can manage your sites on Jarvis Web: publish a workspace folder, update, rename, share or stop it. It needs
  a server with this version.
- A CLI web search can open its top three results in the same step, as Web does. Before, each page took a step
  of its own.
- "Conversation compacted" in the CLI opens with Ctrl+O to show the notes that replaced the older work.
  Page previews can press letter and digit keys.
- Tell the CLI to remember something and it keeps a note for every folder or for this project. It saves
  only your own words, shows each note as it saves it, and forgets one when you ask.
- A message sent while the CLI works gets a short answer before the work continues.
- Web and the interactive CLI offer choices for clarifying questions. A typed answer
  takes precedence over the recommended choice.
- Web can show a setting or propose a change for you to apply. Uploaded images
  have workspace copies, and workspace Python includes Pillow. The CLI stages
  attachments in private session scratch space when local tools have access.

- Web and CLI summarize long tasks before the context window fills. The CLI
  remembers which tool calls the summary covers when a conversation reopens.
  CLI `/context` reports compaction figures.

- Hosted sites expire after 12 hours by default (configurable from 1 hour up to 3 days / 72 hours).
  Expired links return 404 while keeping workspace files and stored releases intact, and can be
  brought back online by asking Jarvis (`site_manage` `resume`) or choosing **Put online** in
  **Sites**.
- Detailed research reports and plans now default to a local `.md` file on the user's computer in
  the CLI (with explicit private Jarvis Web artifacts on request) and to a private artifact in
  Jarvis Web (with explicit `.md` files on request).
- Improved live benchmark reliability across both the Rust CLI and Jarvis Web: removed the
  per-session random `TMPDIR` literal from the native system prompt to restore Strata prefix-cache
  reuse across sessions, added web-lookup stagnation detection and unread-URL hints (`web_search`,
  `web_read`, `reddit_search`, `reddit_read`), added `[S-number]` citation verification against
  opened sources, allowed a second answer-guard correction turn, exempted third-person passive
  verification prose from deed-claim false positives, and isolated auxiliary title-generation
  disconnects in `tools/guide_bench.py`.
- In Web, **Stop** uses the same round button as **Send**, with a solid square in place of the arrow.

- Web shows thinking time beside the clock and token rate for today’s replies only.
  Durations of an hour or more now show hours. The expandable Thought row is gone. Fields and panels share neutral borders in both themes.

- Jarvis Web labels rounded blue bubbles on the right **You** and neutral bubbles on the left **Jarvis**.
  The controls below each bubble line up with its label. Timing stays on the same line as the buttons at every width.
  Long drafts expand above the controls
  without moving Send on any screen size.
  Keyboard focus underlines the effort label after you close Chat options.
- The desktop message box now shows the same buttons as on phones. The desktop
  effort slider opens below short drafts. Attachment and voice controls stay available
  while you type and while Jarvis replies. Text or an attachment replaces **Stop** with **Send**.
- Attached images stay in the browser until you send the message. Use **×** on a
  thumbnail to remove it.
- **Send** or Enter interrupts the current Web reply and starts your message next, including
  pictures. Ctrl+Enter (⌘+Enter on Mac) still queues it.
- **Compact** and **New chat** in the context panel now have visible borders and backgrounds.

- The guide benchmark can pair terminal, one-shot and editor trials on the
  same tasks. It records first checked text and separates time spent on
  tools, titles and summaries. Incomplete runs cannot qualify.
- The desktop Web header keeps workspace tabs on one row. Account limits
  remain in **Usage** after the removal of the status button.
- On phones, switch tabs from the side menu during a conversation. Owners
  can find **Whitelist** and **Usage** at the bottom.
- Web keeps a prioritized steer tied to the browser session that issued it.
  After a restart, Send now authorizes just the selected restored message.
- New Web chats open with one greeting based on local time. Tap
  the name and effort level below a longer draft to open Chat options.
- The terminal and editor stop repeated searches sooner when every match comes
  from an unchanged file Jarvis already read in full.

- The terminal and Web show progress while Jarvis checks the answer. Discarded
  drafts stay out of speech, saved partial replies, replay and terminal scrollback.
  Web also filters legacy draft events before writing or broadcasting them.
- New Web replies retain their completion time, duration and measured generation
  speed across reloads and reconnects. They show tokens per second when available.
  Older replies keep their original data.
- Send now prioritizes one queued message. Stop advances the queue after cancellation.
  Web lets you edit, remove or prioritize a steer until the worker takes it, and
  preserves its identity if it has to wait for the next turn.
- Queue a focused compaction or interrupt the current turn to compact first. On Web,
  use the context window or Chat options. The summary stays on the server, and a
  late summary cannot overwrite a changed chat.
- Web groups file reads and shows elapsed time. Typing switches Stop to Send,
  which uses your Steer or Queue preference. On phones, tap the waiting count
  to manage messages and open Chat options for thinking effort and follow-up preferences.
- The terminal shows the current phase, elapsed time, tool calls and available
  token estimates above the input. The footer shows how to complete partial commands.
  Enter queues `/compact`
  and Ctrl+Enter interrupts and compacts first. Resource readings have equal gaps.
  Unlimited T0 windows show a standard empty bar when space permits.
- Local actions release audit, trust and recovery locks as soon as each write
  finishes. Starting another process no longer prolongs those locks.
- Terminal, one-shot and editor sessions distinguish search, listing and file cursors.
  Three inspection batches without new evidence lead to a report of findings and gaps.
  Editor read receipts show the same source numbers as the answer.
- Jarvis Web and the Rust CLI share `/compact [focus]` to fold earlier turns into a
  structured summary (goals, decisions, files, errors and fixes, next steps) without removing
  visible turns, carrying active tasks and touched files forward. The CLI adds a per-session
  scratch folder (`[client] temp_dir`, `JARVIS_TMPDIR`, or `TMPDIR`) for commands and saved
  tool outputs; Web saves cleared tool outputs under the workspace's `.tmp/tool-results/` for
  `read_file`.
- Web reports when it inspected files without recording an edit. A
  failed save no longer counts as a successful change. An incomplete
  request to read a file counts only if the read ran.
- Web asks for security guidance alongside the design or coding guide
  when a task involves credentials or access control. This also applies
  to plans, short explanations and read-only reviews. Web asks for both
  guides in one step before starting the work.
- In one-shot Ask and Auto-accept edits, the native CLI checks whether
  you explicitly requested a project file for a personal preference.
- Web can answer a question directly on the first turn. It still offers
  all the tools allowed for that profile.
- A request to build a site no longer includes a separate saved artifact
  by default. The native CLI stops retrying after three consecutive
  batches of invalid or duplicate calls that never started. A successful
  guide read resets the count.
- Web and the native CLI pause a search tool after three failures in a row.
  New instructions reset the count. Other permitted sources stay available.
- Web asks once for a correction if the model returns a malformed answer
  without taking any other action.
- Before an automatic file edit in one-shot Ask or Auto-accept edits, the
  native CLI checks whether you asked for a change. Web checks the project
  folder against your request and relevant earlier instructions. A continued
  task keeps its folder even when you refer to it indirectly.
- Web and the native CLI describe which guides apply together. In trusted
  projects the CLI can request a guide on the first turn. Both existing
  permission settings still apply.
- Both clients recognize browser challenges and distinguish snippets from
  opened pages. Jarvis can report which parts of a study it read.
- Both clients flag edits that would insert a whole file into a fragment.
  Web distinguishes invalid edits from permission refusals. The CLI can
  reread a changed file, retry an edit that never started and check its
  result. At the end of a saved turn it invalidates checks if the project
  revision changed.
- Jarvis Web and the CLI now include security guidance for coding and reviews.
  The CLI explains when to load each available tool group and project guide.

- Jarvis Web uses one workspace for conversation, edits, commands and previews.
  New chats start at High effort. Local checks can continue after research. Verbose builds keep their exit status.
- Websites built in chat get private links by default. Verified updates keep the same
  address and audience. Sites can restore the preceding release. Opening Sites
  or visiting a link no longer publishes folders automatically.
- Web artifacts accept multipart text up to 256 KiB. Site and artifact fields stay
  readable in both themes.
- Standalone `jarvis update` now explains how to reinstall the client from Jarvis Web.
- The native CLI starts device sign-in on the first interactive launch when a gateway is configured.
  Piped commands and editor sessions never start sign-in.
- Sandboxed Jarvis Web accounts can host workspace folders as public or private links
  (`/sites/<id>/`) from the new Sites view, served under a sandboxed CSP and metered against
  the account's hourly download limit.
- ACP editor sessions expose a `mode` config option (`coding` and `planning`) that switches
  between full and read-only project tools and persists across session reloads.
- Jarvis Web installs a native `jarvis` command on Linux, macOS and Windows.
  Run `jarvis` in a terminal before using `jarvis acp` in an editor.

- The Rust client preview supports gateway selection, trust management, local memory,
  tool discovery, conversation export and removal. It adds interactive chat,
  one-shot requests, ACP, optional voice, document copies and media attachments.
  It can reopen editor sessions saved by the Python CLI. The terminal has
  a line-based mode for screen readers and limited consoles. It shows a full
  edit before approval and accepts corrections while a tool call is being
  generated. The editor can still process cancellation requests while it
  waits for a model name. Failed Spotify requests keep private connection
  links out of error messages. Use `/wake` to check listening status and `/wake on` to start.
- Signed test builds install alongside the Python CLI. You can try a newer
  build, roll back and remove the native binaries without clearing your profile.
### Changed

- There are no new builds of the terminal client for Macs with an Intel processor for now. An installed one keeps working and stays at its build.
- Jarvis Web and the terminal client share the rules for careful work, and their tools the same names. A site is published and
  changed with one tool and listed with another, one tool keeps, corrects and forgets what should last, and music,
  documents, artifacts, sites, the preview and pictures are loaded when a request needs them
  ([ADR 0094](docs/adr/0094-one-set-of-tools-names-and-guides.md)).
- A command in Jarvis Web may send and fetch 1 GiB, 128 MiB before, and that traffic now counts for the account's hourly
  uploads and downloads. Commands use at most three quarters of the processors and give way to your desktop. A
  tester's commands may open 300 connections a minute and use one hour of processor time an hour; past a limit
  the command is stopped, and Jarvis says why.
- Jarvis Web asks nothing any more before it edits files or runs commands in your workspace, and it hosts a private site as
  soon as it is built, without a preview or a check of the work first. Only what others see takes your own words: opening a
  site to everyone, and any change to one that is open. "Go on" now also continues work in which nothing was asked
  ([ADR 0092](docs/adr/0092-only-going-public-is-asked-about-on-web.md)).
- `/compact` in Jarvis Web, typed or by its button, is now done by the engine as in the terminal client: up to ten minutes,
  longer notes, checked for their headings, and your words after `/compact` come before the usual rules.
- Jarvis Web keeps up to 4 MiB of one reply's work for the next request, 256 KiB before, and sends up to 24 MiB of them.
  What is longer loses the work that is summarized already, never the summary.
- Jarvis Web no longer puts a line marked Verification over a reply. What failed is in Steps, and Jarvis says it in the
  reply itself. Only that nobody knows how the last action ended is still added.
- Jarvis Web goes by your own time zone for the day, the time and the clock of its tools. The page tells it with each
  message.
- The web chat no longer has the button **Jump to start of reply**.
- The guard hook for coding agents no longer refuses `setup`, `start`, `stop` and `restart` of
  `jarvisctl` and `jarvis`.
- Jarvis is no longer told of your other chats unasked, in the voice, `jarvisctl -p` or Jarvis Web. It looks them up when
  what you say calls for it, also when you name no word of them ("what did we talk about last time?"). A chat that began
  with pasted text can now be found without a word to search for, too
  ([ADR 0037](docs/adr/0037-memory-across-sessions.md), amended).
- An update of Jarvis checks the new version with its Rust program instead of Python. A Jarvis so old that it brings no
  programs of its own goes back and says what to run: `git pull` in the checkout and then its `install.sh`.
- `install.sh` works on an install whose checkout was pulled by hand: it brings the Python environment and the Rust
  programs to the checkout before it asks them for anything. Where others can write to the folders of the programs, it
  names each folder and the command that forbids it.
- `jarvisctl stop` stops Jarvis and its model server also when the settings are refused, and says that they are.
  `jarvisctl restart` then stops nothing, because the voice service would not start again.
- `jarvisctl update --apply` says that Jarvis is up to date only when its Python packages are, too. After a `git pull` by
  hand they may not be: it then brings them up to date, restarts what ran and says so. The daily update uses your `uv`
  when the one it was set up with is gone, and fails when there is none.
- `jarvisctl` no longer falls back to Python when its Rust program is not there, does not run, is damaged or could have
  been written by another user. It says which of these it is and what to run, and ends with 127. After a
  `git pull` by hand it does the same, but `jarvisctl update` and `jarvisctl doctor` still work then.
- `python -m jarvis_host.cli` is no longer a second way to run `jarvisctl`: it does only what the Rust program hands it.
  `jarvisctl say` and `speech-test` now ask for a repair, as the other commands do, when the Rust program is of another
  version than the checkout.
- SearXNG runs the image of 23 December 2026 (2026.12.23-83df62b08).
- The Rust program of `jarvisctl` answers every command itself. It starts Python only for the voice (`run`, `speech`,
  `say`, `speech-test`) and for `-p`. A mistake on the
  line, refused settings, a model server on another machine and one that does not answer are told as before; where
  Python stopped with a traceback, `jarvisctl` now says what is wrong.
- `jarvis-web` answers every request of Jarvis Web itself, also on a site without accounts (`--local`) and when a file of
  an account is missing or from an earlier version. A request that is not written as the standards have it is
  refused, and the head of one has to come within 30 seconds. `--local` no longer takes `--page`.
- The audit log keeps the words of a note (`remember`) only as their length and SHA-256, as it does for long-term
  memories. The request that asked for the note is still in it as you said it.
- `jarvisctl plugins` is written in Rust and starts without Python. It says and does the same, with these differences:
  `uninstall` refuses while another command works on the plugins, disables the plugin before it deletes anything, and
  keeps a repository that another enabled plugin uses. `install` keeps a plugin that another command enabled meanwhile.
- The Rust program behind `jarvisctl` also sets Jarvis up, starts, stops, restarts, updates and uninstalls it, and
  copies the host's older files (`migrate-paths`). They take about 100 ms where they took 400 to 700, beside what systemd needs. `migrate-paths` now copies each file and folder whole or not at all, so one that was cut
  short is copied again the next time. The new folders are private.
- `jarvisctl update --apply` finishes an update that a power cut or a kill ended in the middle, or goes back to the version
  before it, and starts again what that update had stopped. `jarvisctl doctor` says when there is one. When Git cannot
  move all of the checkout, what it had moved is put back before the services start.
- `jarvisctl uninstall` does nothing while an update runs, and looks again whose a unit is after you agreed. For an agent
  `jarvisctl setup --remote` takes the key from the standard input alone.
- Jarvis Web reads the pages that the terminal client looks up in a small process of its own, `jarvis-reader`. Each page
  is read in a sandbox without a network or your files, within limits of time and memory, so a page that hangs or crashes
  its reader costs that look-up alone. The process ends after a minute without use; the next page then takes about a third
  of a second longer. It needs `bwrap` (the `bubblewrap` package)
  ([ADR 0087](docs/adr/0087-a-small-process-reads-pages.md)).
- What looks like a secret is left out of the settings files Jarvis reads about itself, whatever its key is called. A
  secret in quotes is left out to its last word, and so is all under a heading such as `[credentials]`, a value on the
  line after its key, and what is called `pass`, `cookie` or `password2`. A folder in the place of such a file is said
  to be no file.
- A file that Jarvis Web fetches for you is saved only when all of it came, and a site that answers too slowly is given
  up after 30 seconds.
- `jarvisctl doctor` looks at every part at the same time, and reads a model file whole only when it is new or changed
  since the last look; before, it read all of them each time. A service, a program or a drive that hangs costs a
  limited time, and is named. The doctor also works when the Python part of Jarvis does not run, which it then says.
- `jarvisctl doctor` says when `jarvisctl` never starts its Rust program, why, and how to mend it: when a group may write
  to the program, for example, or when `host-rs/target` is a link out of the checkout.
- `jarvisctl doctor --essential`, which `install.sh` runs, reports a speech server on another computer that does not
  answer as a note, so an installation goes on without it.
- `jarvisctl doctor` says why the file with the model server's key is refused, puts quotes around the paths in the
  commands it proposes, and shows control characters in names and answers as `�`.
- When the speech process does not answer, `jarvisctl doctor` gives the command that restarts it.
- `redact_docx`, `redact_xlsx` and `redact_pdf` find a value beside or below its label, in tables, merged cells and over
  two lines, in the usual ways of writing phone numbers, dates and record numbers. Once a label has told what a record
  number or date of birth is, it is taken out everywhere in the document. The tools look through the whole file and
  refuse what they cannot check, such as a PDF whose font does not say which letters it draws, or slanted text that may
  hold a value. In a workbook, the labels of a form stay.
- `redact_pdf` takes about a second for ten pages instead of ten.
- `edit_document` with `redact` takes the phrase out of the whole file, and refuses a PDF that still shows it elsewhere.
- In the terminal client, a changed PDF field shows its value as its kind asks for: over several lines, as stars for a
  password, or one letter to a box.
- `jarvisctl speed`, `voice`, `language`, `tools NAME on|off`, `pc-audio` and `wake` answer in about 10 ms where they took
  about half a second. They leave the rest of your settings file as you wrote it, and languages added by
  two commands at the same moment both stay. A blend with less than half a percent of a voice is refused: it was saved, and
  Jarvis could not speak with it.
- The terminal client and Jarvis Web work out sums as the voice service does: `5% mod 3`, `min(1, 2,)` and
  `17 // e` have the same answer everywhere. A number with a comma for its thousands is refused also between other
  numbers, and a sum that cannot be worked out says why in the same words.
- Sums are read in more of the ways people and programs write them: `202 - 1e-05`, `10 !`, `1_000%`. One with a comma
  for its thousands, as in `1,234 * 2`, says so and is written again.
- When another program holds the saved reminders for more than five seconds, Jarvis says so and changes nothing. What
  is due meanwhile is said or done once they are free.
- Session transcripts keep a tool call's arguments as the model wrote them only when they are readable JSON. Of any
  others they keep the length.
- What looks like a token is left out of the log lines of a sandboxed program, whichever field it is in. A session
  transcript whose last line is longer than any that Jarvis writes goes on without that line being read.
- Jarvis opens an address that holds a key, a token, a password or a card number only when the conversation gave it, exactly
  so: you wrote it, also in an earlier message, a search returned it, or a page showed it. A preview, a file or a command
  counts too while no text of the web is in the conversation. Links with a signature or a token open as before, and so do
  links to a commit and the addresses of a preview. The audit log keeps
  an address with a secret, and a key typed into a form, only as a length and a SHA-256.
- The terminal client holds the pages it reads to the same rule, also in an editor, with `jarvis -p` and for the people in a call.
  It decides on your computer, and a resumed or compacted chat still knows the addresses it was given.
- Jarvis is told to enter your personal details, sign-ins and payment data into a page only when the conversation calls for it,
  such as signing in to a site you build together. It leaves other forms alone, and writes no personal details into an
  address itself.
- `browser_act` types anything into a preview, a password from a file or a command included. Into another site's page it types
  a password only when you wrote it in the conversation. The records of the call and of what the page shows after it have
  `[password]` or `[typed words]` in its place. Your own message, Jarvis's reply and what goes into an ordinary text field
  are kept as they are.
- Web searches and look-ups of places see through characters that never show: a card number, an e-mail address, a phone
  number or a private address with some of them in it is told like any other. So is one spelled with percent signs or
  cut over the parts of an address, and a card number in any script or grouping. In a search, so is a known kind of
  key cut over several words, and one with letters of another script that look Latin.
- The terminal client holds its searches and the places of the weather to the same rule before they leave your computer.
- `pwd=`, `passwd=` and `pw=` name a password in logs and transcripts, as `password=` does. A folder behind them stays.
- `jarvis-tools` makes, changes, shows and deletes what Jarvis saves under `artifacts/`. A file there that is changed keeps
  its rights, and one that has a second name on disk (a hard link) is neither read nor changed.
- The check that decides whether a tool call may run is in Rust, by the same rules
  ([ADR 0086](docs/adr/0086-the-gate-moves-to-rust.md)).
- Reports and plans that Jarvis saves as artifacts all have the same design. Jarvis gives the facts, the text and the
  numbers of charts, and `jarvis-tools` builds the page, so a small change no longer rewrites it. Any other web page
  is a Site. HTML artifacts you already have stay as they are until someone edits or renames them. Other HTML among
  the artifacts, and a report edited by hand, is shown as its text. **New artifact** offers Markdown and code.
- Whoever opens a shared report gets only what its page shows. A long report is shown to Jarvis by section, and it
  changes only the sections it was shown whole.
- **Terminal client: run `jarvis update` to save reports and plans.** Your server now builds their pages, so they look the
  same as those of Jarvis Web, and changing one line no longer sends the whole page. An older client can still save
  Markdown and code. When it tries to save a report as a page, Jarvis tells you to update.
- `jarvisctl` without a command, its `--help`, `--version`, `status`, `logs`, `pause`, `resume`, `hush` and `unload`, and `speed`,
  `pc-audio` and `wake` without a value answer in milliseconds. A Rust program answers them. Ctrl+C now ends `pause`, `resume` and `hush` at once
  when the voice service does not answer, and they wait ten seconds for the whole answer, not for each part of it.
  Settings that nothing reads any more are named as before, and no longer send every command to Python. A `config.toml`
  in a form that only TOML 1.1 has is refused as before, for the services cannot read it. The same program
  writes `archive`, and one that is broken off leaves no file. It does `forget --everything`, too, which no longer
  follows a linked `sandbox` folder to the transcripts there, and deletes nothing when its question cannot be shown.
  All of them also answer from Rust in the sandbox profile and, as far as they have an answer for one, for an agent.
- Switching the model while the model server is off no longer starts it. `jarvisctl model coding` then changes what the
  server loads when you start it next, and says so. A server that you stop during a switch stays stopped, also when it
  takes long to stop.
- A switch of the model counts as soon as the restarted server answers, not after the whole load. If the command or the
  service ends while the model loads, the mode and the server stay on the same model. The voice service mends within a
  minute what a switch killed before that left behind. Ctrl+C while the model loads ends only the waiting.
- `jarvisctl model` and `jarvisctl profile` are answered by the Rust program, also when they switch, with the same words,
  exit codes and `--agent` line.
- `jarvisctl spotify-login` is answered by the Rust program too, with the same words, exit codes and permissions. The page in
  the browser says that Jarvis is connected only once the login is saved, and a login that cannot be saved is told as such.
  Only a browser that runs as the same user of the PC can bring the login back.
- `jarvisctl tools` is answered by the Rust program too, in about 10 ms instead of half a second, with the same words and
  exit codes. It says once that Jarvis's own folder cannot be used, no longer repeats which of Omarchy's guides do not fit,
  and does not make the folder only to list the tools.
- `jarvisctl webchat` is answered by the Rust program too, all but `serve`, in about 10 ms instead of most of a
  second, with the same words and exit codes. A file that is damaged, or locked for too long, is told in one line.
  A tier for a person with several sign-ins is set for all of them or for none.
- `jarvisctl webchat usage` prints each account's name as plain text, and Jarvis Web is open only where no file
  `maintenance` is, whatever kind of file it is.
- `jarvisctl memory` is answered by the Rust program too, with the same words, exit codes and `--agent` line. When one of
  several memories cannot be forgotten, the audit log now names those that were; before, it named none. When the audit
  log cannot be written, the command says so and ends with 1; before, only the log files told of it.
- `jarvis memory` in the terminal client says that a linked folder is why it cannot use its memories, as when
  `~/.local/state` is on another drive. It stopped there before, too, with "unable to open database file". The client
  still keeps nothing behind a link. `jarvisctl` and Jarvis itself do.
- The terminal client keeps its audit log as the host does. `privacy.keep_days` (30 by default) and
  `privacy.audit_text` now apply to it. A log that reaches 5 MB is moved aside, with five older ones kept, which
  `jarvis archive` and `jarvis forget` include. Two clients never write at once, and secrets in an event are masked.
  Before, the log grew without end. Each event has its time under `ts`, as on the host. A log that cannot be moved
  aside is written on, on the host too, where the event and an older log were lost. `jarvis archive` and
  `jarvis forget` wait until no other client writes to it, and a word other than `full` or `digest` for
  `privacy.audit_text` is reported.
- A long request goes on when its earlier work cannot be summarized: the oldest steps are left out, and the model is
  told so. It ended with an error before in the terminal client, in Coding chats on the web and on the Rust engine.
- Reports saved as HTML artifacts work as they were made when you preview or share them: their styles show and the
  contents list folds. Only the script of Jarvis's own reports runs; one that an artifact brings itself does not.
- Secrets are masked by one rule in the voice service, Jarvis Web and the terminal client, so none shows what another
  hides. The voice service and Jarvis Web now also mask what follows `password=`, `token=`, `api_key=` and `secret=`,
  shorter keys, the user name in a URL's login, and fields such as `password`. No part of a key stays: before, the
  first 6 and last 4 characters did. Long-term memory refuses the same shapes everywhere. The terminal client no longer
  masks the end of ordinary words such as "risk-assessment" or "Risk-Classification". Values such as `password=None` and
  comparisons such as `password==entered` stay. A key that a terminal's colour or an unseen character stands before or
  in is masked too, also in the titles of chats.
- Long-term memory refuses a card number that stands among other numbers, as with its expiry date
  ("4111 1111 1111 1111 12/27") or a house number before it. Before, most of these were kept, and a web search that held
  one was sent. A number that begins as no card does is no longer taken for one, so two phone numbers in a row are
  kept. What is already kept stays as it is.
- The terminal client's input history leaves out every line that gives a value to the name of a secret, such as
  `cookie: ...`, `passwd=...` or a password in JSON. Before, it knew only `token`, `api_key`, `password` and `secret`.
- `jarvis memory correct` sees that a memory is already kept in Hindi and other scripts with vowel signs, as `jarvisctl`
  does. Before, it kept the same words twice.
- Jarvis reads the certificates for its model client once and not for each call, which took 3 to 4 ms a time: about
  10 ms less for a request with one tool.
- Every setting of the host, with its limits, is now defined once, in `contracts/settings.json`. The configuration page
  gains the keys of `[chat]` and `[channels]`, `audio.fallback_voice` and `apps.installed`, and the right limit of
  `persona.personality`, 4,000 characters. `config.example.toml` now has every setting.
- Ten settings that nothing in the host read any more are gone: `resume`, `verbosity`, `toolbar`, `project_line`, `time_format`,
  `while_working`, `reply_text`, `ask_timeout_s` and `history_size` of `[chat]`, and `audio.pc_audio_cooldown_s`. A file that has
  them still loads, and the log says which to remove. The terminal client keeps its own.
- As they start, the voice service, Jarvis Web, the speech process and `jarvisctl acp` also read
  `config.toml` with a new reader written in Rust, to compare the two. Jarvis still uses the old reader's values. The log names
  a key they read differently, never its value.
- The host no longer reads a `[client]` section in its `config.toml`. It was only ever for the terminal client,
  which has its own file. The section may stay.
- Opening a chat that no longer exists in Jarvis Web shows the home page, without a message.
- What the terminal client says on Linux is called `Jarvis` in a sound mixer, not `pw-cat`.
- When a step is refused or fails, the terminal client's model is told which one, why, and what it may do next. An
  answer that claims more than what worked is corrected with the names of the actions that did not.
- During maintenance, and when the page cannot reach the server, Jarvis Web shows people who are signed out the
  maintenance screen, not the sign-in page. The screen has no button to try again: it goes on by itself when Jarvis
  is back. An account without access gets a page that says so. The sign-in page shows only the ways to sign in.
- Jarvis Web signs you out only after 14 days without using it. Before, a sign-in ended 14 days after it was made,
  however often you came back. With more than 12 browsers on one login, the one unused longest is signed out, not the oldest.
- With `audio.speech_server` set, only that server turns speech into text: Voxtype on this PC no longer takes
  over when it fails, and its settings and model are left alone. A recording is sent again once after a failed
  connection or a 5xx, and waits up to 20 s for a busy server. When that fails too, Jarvis says it can't reach
  what turns speech into text, Jarvis Web says speech is unavailable, and a video goes on without its sound.
  With the setting empty nothing changes (ADR 0057).
- `jarvisctl --version` and `--help` answer several times faster: a command's code loads only
  once the command line is read.
- Jarvis Web starts on each message sooner: the process that answers it no longer loads the
  speech or number libraries.
- The thinking effort that turns thinking off reads **None** everywhere. The web page called it **Off**. The CLI's
  settings show each effort with a capital, as the page does.
- Editors that use `jarvisctl acp` can send prompts of up to 131,072 characters, as with the CLI. The limit
  was 100,000.
- `jarvisctl acp` reports a busy session with error -32003, as the CLI does. It used -32000, which editors read as
  "sign in".
- A chat stopped while a step was running shows that step as **Stopped** after a reload, too. It changed to **Not
  confirmed** before.
- Jarvis Web writes amounts and times as the CLI does: `320.0k` tokens, file sizes such as `1.5 MB` for
  1,500,000 bytes, in file lists too, `Done in 2m 10s · 91 TPS`, and the date of a limit that starts again in a week
  or more. A compaction line keeps its full figures, such as `12,345 to 3,400 tokens`, before and after a reload.
- A refused file transfer says how long the wait is, without the server's own clock time.
- A chat title typed in Jarvis Web is refused at once when it has more than 72 characters.
- Jarvis Web finds questions at the end of a longer reply, too, and shows their choices below it, as the CLI does. The
  CLI also accepts questions whose separating line holds spaces.
- Shared pages show `2*3*4` and `2**3` as written. They were italic or bold before.
- Jarvis Web says at once when an address you share with or allow is not one the server takes.
- `[client] server_url` in the settings refuses a path with spaces or with `.` or `..` steps, as `jarvis server` does.
- Slash commands that the CLI and Jarvis Web share have the same descriptions.
- The Omarchy panel names each voice as Jarvis says it. It worked a name out of the voice's id before.
- The voice chat dates requests as Jarvis Web does: `4:16 PM` today, then `Yesterday 9:56 PM` and `Nov 28, 9:56 PM`.
  On a 24-hour clock it writes `09:37`, not `9:37`.
- In hands-free mode, the web page sends speech of over 30 seconds in parts, as the CLI does. The server ignored
  the rest, so a wake word late in a long speech was missed. The page also ends the connection when the server
  reports a wake word without speech having been sent.
- The web page refuses microphone settings from a server that would stream silence, as the CLI does.
- The CLI opens Jarvis Web files whose names use decomposed letters, and files in paths of up to 512 characters and 16
  folders, as Jarvis Web does. It listed them as unavailable before. A file it saves under such a name is reported as
  saved, under the name Jarvis Web gives it.
- The preview of a long file in Jarvis Web says that it shows only the start. It named a size before.
- In hands-free mode, the web page uses only the speech detector it was built for, also when it kept another one.
- Jarvis Web keeps up to 500 characters of each open task when it compacts a chat. It kept 200.
- The CLI's `/usage` page marks a limit as nearly used where the server says so. It always did so at 80%.
- In Jarvis Web, commands keep network access after Jarvis reads files, command output or web
  pages. Only a connection to a host that a web page or other outside text named, and you did not, is
  refused. Jarvis names that host, and you can ask for it in your next message.
- In Jarvis Web, file tools open every file in the workspace, including names such as
  `password-reset.tsx`, `secrets.py`, `.env` and `.npmrc`. Previews and sites still leave out
  credential files.
- Node's own `fetch` and `http` reach the internet from Jarvis Web's workspace. They had no network before.
- A command in Jarvis Web's workspace can reach a server it started, by `localhost` or address. The proxy
  refused both.
- Jarvis Web's workspace has Git and the SQLite command line. Git clones over HTTPS, without SSH.
  Commits use a neutral author until you set your own with `git config`.
- Jarvis Web's check of what you asked for no longer blocks commands or hides Bash. If you asked for no
  changes, a command runs with a read-only workspace. If the check cannot finish, commands
  and file changes go ahead within the limits it already found, but no site changes. Naming a project no longer keeps commands from writing outside
  it, unless you say nothing else may change.
- Jarvis Web understands "run no commands" and "change no files" in any wording or language. Fixed
  phrases such as "just answer" no longer switch anything off.
- In Web, **Artifacts** is laid out like the rest of **Files**: one list with columns, search, sorting and
  a filter by type, and a **Public** or **Shared** label on artifacts other people can open. The forms for
  creating and sharing look like those on **Sites**.
- In Web, a page you open again shows its last contents at once, then updates them. Memories stay on
  screen while a search runs.
- In Web, a refresh shows the sidebar, the page's name and any search box at once. Placeholders the size of
  the real rows stand in for what is still loading, so the page no longer jumps when the content arrives.
- In Web, **Files** shows the storage used at the top, beside **Upload**. On a phone it is above the search box.
- In Web, **Open**, **Copy link** and **Manage** on **Sites** look like buttons.
- Web shows Jarvis's name in its own typeface instead of a logo, and a spinner while Jarvis works. The
  browser tab has a new icon, a round shape with a small dot beside it. The dot is amber while Jarvis
  works and green when a reply is ready.
- Web's appearance and chat settings are saved to your account, so every browser you sign in to shows the
  same ones. The first browser that has changed any of them brings its choices along.
  Hands-free listening stays with the browser. **Clock** is now **Time Format**.
- **Computers** in Web's account settings is now **Devices**. It also lists signed-in browsers, marks the
  one you are using and lets you sign the others out.
- Web's Diagnostics opens with **Core**: whether the AI model, web search, speech and the wake word work now. CPU,
  RAM, GPU and VRAM are bars that turn amber at 70% and red at 90%. The page and its API no longer give the
  model's name, the open chat's context, request counts, your last reply, speech model names or how full your workspace is.

- Web lists its pages in the sidebar, above your recent chats, in place of the bars at the top and
  bottom. On a phone, every page has one bar with the menu, the page's name and its actions. In a
  chat those are **Chat options** and, once it has messages, **New chat**. The pages are real links, so they can open in a new tab. On a desktop
  the sidebar can be hidden.
- Your name at the foot of Web's sidebar opens one **Settings** window. **Account** has your sign-in methods, Spotify,
  signed-in computers and **Sign out**, next to personality, appearance, chat and diagnostics. **CLI & ACP** is in the page list.
  A tester's **Usage** is there too, so it no longer has a page of its own. On a phone, Settings is a list that opens one
  section at a time.
- Web keeps the chat's todo list pinned above the message box, in view wherever you scroll. Folded, it is one
  line with the task being done and how many are finished. A run that stops with tasks left says "Unfinished".
- **Sites** shows each site's state, with its link, **Open** and **Copy link** while it is online, and everything else
  under **Manage**. **Memory** is now **Memories**, a plain list with a **Select** mode, and its search covers your
  instructions too.
- Web shows a reply as plain text on the page, in place of a grey bubble with a name above it. Screen readers still
  hear who speaks. The page fills the window beside the sidebar, without a frame.
- Web has one blue accent over neutral greys. Only fields you type in have an outline: buttons, selects and choices are
  plain fills. Errors, notes and destructive buttons stand apart by their words, icon and tint. The usage and context
  meters share one blue, and formulas have a **Copy** button.
- Web draws text diagrams in the computer's own fixed-width font, so their lines meet on any computer, and shows
  no symbol its fonts lack. The tab's title no longer starts with a dot.
- Web's Files, Sites, Memories, Whitelist and Usage load again when you return to the tab after 15 seconds or
  more, so their refresh buttons are gone.
- Web shows the result of `/copy`, `/export`, `/theme`, `/speak` and `/display` above the message box,
  follows the system's request for more contrast, and loads a smaller script.
- In Web's **Sites**, **Set time** changes only how long a site stays online, counted from now. The result of a
  change appears beside that site.
- Web says above the message box when the five-hour or weekly limit is used up, or the account is paused, before you send.
- The owner's **Usage** page in Web is one table: each person's use of both limits, files moved this hour and tier, with
  **Reset usage** and **Pause access** in a menu. It no longer lists people's computers or signs them out.
- Web's **Files** lines up with the other pages until you open a file, and its download button says what it downloads.
  Empty **Sites** and **Memories** pages say what belongs there.
- Web shows what a button does in a small label of its own instead of the browser's, and the **+** in the message box is
  a smaller circle.
- Web evens out the space between the buttons and the time under each message, and shows **Stopped** as plain words beside
  the time. The home page sits lower in a tall window, and on a phone your recent chats are just above the message box.
- Web on a phone held sideways keeps messages in view while a reply runs with a todo list, and shows
  the home greeting with extra-large text.

- Jarvis Web shows availability, queue length and personal limits together in Chat.
  Status and usage refresh together, with warnings at 80% and 100%. Open the
  context meter for the remaining tokens and total capacity.
- New chats offer recent conversations and shortcuts. Files shows folder counts
  and sizes. Memory puts search and saved instructions together. Speak replies
  moved to Speech, where unsaved voice choices survive a change of tab.
- Owners can open Whitelist and Usage from the top navigation. Whitelist
  groups members and pending invites separately. Open a person’s menu for
  timestamps, approval IDs or access removal.
- CLI & ACP walks through installation and first sign-in.

- In Jarvis Web, Files can filter a folder, sort by name, size or date and switch between
  list and grid. Markdown opens in Preview. The tab reuses previews for matching file revisions.
- Artifacts now live in a permanent folder in Files. Old links still open, and the
  editor shows the full text of artifacts up to 256 KiB before you share them.
  To host a folder, use **Sites → New site**.
- The Web clock preference also applies to file changes, sites and refresh times.
- Jarvis Web now describes its role in your workspace in Profile settings and in chat.

- The Rust CLI redraws chat as you resize a tmux pane. It uses the alternate
  screen to keep redraws out of terminal scrollback. On exit, it restores
  the shell and prints the conversation once.

- The Rust CLI keeps approval choices, settings and drafts visible in short
  terminals. Replies reflow as you resize. Ctrl+O expands grouped file reads.
  The footer and `/context` use the same estimate, and completed replies
  report blocked actions. Esc keeps a partial reply and your unsent draft.
  Switching back to Ask keeps chat open even in an untrusted folder.

- CI runs static checks alongside three test partitions and reports combined coverage.
  Native builds run independently on six targets. CI dropped the dedicated Python
  wheel jobs and tag checks. Weekly runs exclude workspace packages from dependency
  audits and repeat two wake clip tests.

- The Rust CLI (`jarvis-rs`) now streams model steps over the persistent gateway
  WebSocket (`/gateway/v1/chat/ws`) with startup pre-warming, `TCP_NODELAY`,
  opt-in in-band cancellation (immediately aborting upstream Strata streams even
  mid-prefill while keeping the WebSocket open), bounded zlib binary framing for
  large conversation payloads, single-parse delta relay on the host gateway,
  intra-turn `reasoning_content` preservation for Strata/Qwen4 KV-cache reuse
  (stripped before saving sessions), and automatic HTTP/SSE fallback for older
  gateways.
- The Rust terminal now includes hours in long-running elapsed and completion
  timers (e.g. `1h 44m 1s`), runs safe non-disruptive slash commands immediately
  during active turns while queueing disruptive commands (`/clear`, `/resume`,
  `/compact`, `/model`) for end of turn, passes the active `12h`/`24h` time
  format to the model prompt, and instructs the model to run one-off scripts
  inline and clean up temporary artifacts.
- The Rust CLI matches `dev` behavior for long terminal/print runs (no overall
  step, tool, or time caps outside editor mode), non-blocking interrupted-work
  recovery guidance, `sudo` credential-input parsing across shell checks, TUI
  input, and redaction, `b<build>` version display on packaged builds, macOS
  system-root symlink handling, and normalized Windows profile paths.
- The Rust terminal saves submitted images and videos with their conversation.
  Each turn lists the file types and relative paths. See `/status` for the directory.
- Rust shows the latest streamed text even when the server pauses. Settings
  show wake listening as off during a text-only session.
- Editor approvals expire after the configured wait and reject ambiguous replies.
  An idle gateway with no loaded model now reports its state correctly.
- Explicit YOLO modes apply to local document copies. Tool receipts keep
  audit-only fields private. Purging native sessions lists the removed directories.

- The native Windows installer selects the launcher for the host CPU even
  when run from an emulated shell.
- On macOS, simultaneous first saves of terminal history now share a single
  lock file.
- The Rust editor client stops pending replies on disconnect and releases
  sessions when the sign-in changes. If saving an effort change fails, the
  previous setting stays in effect.
- The Rust terminal shows CPU and memory use on Windows, plus graphics
  readings when available. On WSL it labels guest readings separately.
- The Rust terminal keeps the project name visible in narrow windows and
  labels the settings shortcuts when space permits.
- The Rust preview refreshes the context estimate after `/compact` and counts
  the summary. Memory listings respect the selected time zone on Windows.
  The standalone listener reports failed transcriptions while it keeps listening.

- The Python CLI and ACP reuse an authenticated WebSocket for model steps. Older
  gateways still work over HTTP. Terminal progress distinguishes a new model step
  from a retry.

- Web Bash commands proposed from file or command output keep workspace write access. The
  exact-command-only rule from the previous change is gone.

- Web Bash commands now run for up to 300 seconds by default (was 180); `--command-seconds` still
  sets the limit.

- Jarvis Web no longer adds a verification banner for routine command success or resurfaces
  old command failures in new replies. Steps keeps the command results.
- Browser replies change lasting instructions only when the user asks for a standing preference
  for future chats. Directions for one conversation stay in that conversation. A removal or
  replacement must be explicitly requested by instruction number.
- Targeted Web edits need the matching passage of the current file, not unrelated pages.

- Jarvis Web treats direct archive-extraction follow-ups as Bash requests without a second
  permission prompt or a repeated filename. A silent successful download no longer makes
  the next command read-only.

- Jarvis Web no longer keeps commands read-only after a file change fails or is refused.
  Such a change fails on its own; commands keep the write access the request allowed, and
  only a pending replacement review holds them read-only.
- The reply distinguishes a command that never started from a Bash failure.

- Jarvis Web shows one verification summary per reply instead of repeating it in chat.
- Jarvis Web no longer automatically brings outside-derived memories into isolated workspace
  requests. Explicit memory search still returns matching memories with their original source.

- Jarvis Web allows up to 128 MiB of proxied transfers per Bash command, so ordinary
  dependency downloads are less likely to be cut short. Network access is unchanged.

- Jarvis Web can run requested workspace scripts without switching to Coding mode. A script can
  create its normal workspace outputs without authorizing separate file edits, and explicit
  read-only requests cannot write.

- Jarvis Web retries a truncated workspace authorization check once instead of refusing every
  Bash command in the turn after a truncated model response.

- Jarvis Web treats requested builds and commands that produce workspace files as workspace
  changes. Verification distinguishes commands that failed or stopped from commands that did
  not start. It keeps earlier failures in the record without reporting them as new.

- Python CLI 0.1.2 no longer mistakes program flags such as `pacman -Syu` for
  sudo's own flags. Shell calls with possible sudo password input no longer
  stop in YOLO or an already-approved session. Jarvis hides their output;
  it still won't ask for approval without showing the command.
- The CLI installs voice packages on first use. Text chat, ACP and document
  tools now work on systems without ONNX Runtime. The installer checks
  saved sign-ins and prints the command path and how to recover from a failed login.
- CLI updates reuse unchanged dependencies and remove unused releases
  after open sessions close. Shallow builds need the full release commit count.

- Jarvis distinguishes overall CPU load from the programs using the most
  CPU. The tool benchmark now returns ranked programs for unnamed searches.
- `jarvisctl status --performance` shows local Strata timings, cache reuse,
  draft acceptance and memory use without sending a prompt.
- A style note that mentions today no longer moves the prompt cache boundary.
  When context runs low, earlier tool results keep both ends and their data labels.
  After edits, the CLI groups net line changes and subsequent check exits by file.
- Web searches and page reads share one line. Expand it to see individual
  results. Skipped searches do not count. The footer and `/help` explain
  which actions need approval.
- The CLI no longer counts “Done” as a second action when reporting a
  successful edit. A failed edit to a second file still prompts a check.
- Scroll through a live reply without losing your place. Press Ctrl+End to
  follow it again. Long previews keep streaming past 4,000 characters.
  Paragraph breaks stay in place when the reply finishes.
  Replies wrap to the available width. Pinned and earlier prompts use a
  dark background even when the terminal maps bright black to light gray.
- Progress messages stay visible. Click an operation summary to see its
  details or press Ctrl+O to expand or collapse all groups.
- Shift+Tab now includes Plan for research without changes. The footer
  explains the current mode and `/help` lists them all.
- The CLI tells the model which OS and shell it uses. A missing executable
  counts as a failed command.
- When a public news page returns no text, the CLI looks for indexed
  snippets from the same section and labels them as snippets.
- The CLI can read and edit files across local drives. Commands and edit targets
  from local files and command output use the selected approval mode. Shift+Tab now includes YOLOFR
  (`--yolofr`), which skips local prompts and permits repeated commands.
  It can act on instructions from untrusted content. Remote permissions stay unchanged.
- Auto-accept edits and both YOLO modes handle an exact match for the whole
  file as a replacement, including single-line files.
- On Linux, Ask and Auto-accept edits now recognize system utilities
  through symbolic links. A different program with the same name needs command approval.
- Short terminals keep approval choices visible while you page through the
  action. The session picker distinguishes untitled conversations by ID.
  Resuming on Windows no longer prints the welcome banner below the history.
- The terminal keeps the multiplication signs in expressions like `7*4 + 3*5`.
- Esc stops waiting for stalled gateway tools. When a command times out
  or you cancel it, Jarvis asks Windows to stop the command and its children.
- The CLI retries failed connections up to twice when the model request has
  not started. It shows connection progress and a single error if the
  connection fails. Use `/recovery` to see which kinds of actions have no
  confirmed outcome.
- Jarvis keeps working past five progress updates when it makes progress.
  The CLI groups repeated skips and delivers usage warnings after the reply.

- Use `/compact` to summarize older turns and keep the latest exchange.
  The CLI now compacts older receipts when the recovery record fills up. If
  Jarvis submits a shell as a direct check while a plan is open, it can
  finish independent file inspection without retrying the command.

- The CLI now tracks multi-step work and prompts Jarvis to continue after a
  status update when tasks remain. When the CLI blocks an action because the
  action or its target came from external content, the message names the source
  and explains that you need to request the action explicitly.

- Windows shell commands preserve quoted PowerShell text. The terminal separates
  the banner from the conversation and identifies blocked and duplicate calls.
  Context usage stays visible during work. Project file errors omit the absolute path.

- Windows Terminal uses narrower rows and simpler status marks. Native Windows
  reads system counters and WSL labels guest readings. The live line shows
  command phases, model progress and time since the last update.
- Direct checks accept `&&` sequences and stop at the first failure. The CLI
  masks password input to sudo and blocks it in direct terminal commands too.
  Project scans have a time budget, including scans of empty folders.
- CLI updates check compatibility with the installed launcher. The CLI
  warns when the recovery record is full.

- Manual and automatic CLI updates check a separate installation before the
  next launch switches to it. An interruption leaves a complete build available.

- The CLI distinguishes direct checks from shell commands. It explains when
  recovery blocks a command or a result could not be saved. These stops end
  the request without retrying.

- Web chat can create, edit and redact PDF, Word and Excel copies in Files.
  The upload button accepts one document up to 16 MiB and keeps existing files.

- In local and Web coding sessions, Jarvis can use REA to inspect files and compare builds.

- The CLI can create simple PDF, Word and Excel forms, change text or fields in
  a separate copy and remove common identifiers locally. A cleared field stays
  empty. Inline redactions use `[REDACTED]`. PDF pattern removal produces flat pages.

- The CLI shows zero entries for empty folders and zero matches for empty
  searches in compact output. Preview controls accept references with or
  without `@`. Previews flag broken fragments, sample links, hidden main content and
  horizontal overflow. They flag navigation targets that may land under a
  sticky header and PDF downloads that point to a different format.
  Viewport checks accept a width alone. Large wheel
  movements stop at 2,000 pixels per axis. Unverified observations stay in
  `/steps`.
- The CLI asks Jarvis to reuse existing code and dependencies. A new linting
  guide covers project checks, formatting and type checking.
- The CLI lists only optional groups it can load. Disabling the preview
  browser also hides its controls.
- Jarvis can see the rendered page in interactive CLI previews. Opening a
  preview or changing its size sends the isolated viewport to the model.
- Interactive chats can serve a public static folder with Bun. Jarvis checks
  the loopback URL, keeps it in the final reply and stops the server when the
  chat closes.
  The frontend guide covers stack choice, responsive layout and working links.
- Chunk receipts show how to continue a file. A Boolean append flag uses
  the same checks as append mode. Jarvis can make
  an exact edit in a file it just created while the bytes match. A refused edit
  pauses web and Reddit searches for the rest of the request.

- The voice cloning tool can match the frequency balance of a Pocket voice to clean reference
  recordings and shorten long pauses. `tune` saves a new voice and leaves the original intact.

- Pocket TTS preserves decimals and abbreviations, speaks percentages in full and trims
  excess silence around each chunk. Cloning can replay a prepared WAV, adjust the cleaning
  mix and compare pitch ranges against a reference over multiple takes. Evaluation rejects
  unchanged copies of the recordings used to build a new voice.

- Voice builds can mute sounds between phrases with `--speech-only`. The splitter and Pocket
  prompt builder prefer quiet breaks, and reference levelling leaves room for loud peaks.

- The cloning tools use the host settings and skip silence. Clips from one recording stay
  together during validation. BlueTTS keeps the better fitting stage. Both engines apply saved
  gain during evaluation and compare only the frequencies both recordings can contain.

- The CLI splits oversized file writes automatically and keeps one review per
  change. Preview measurements can be read without an expected value. The
  frontend guide recommends an OS-assigned loopback port for local sites.

- The CLI checks for read-only sign-in storage before refreshing and explains
  how to sign in again if the gateway rejects the saved login.

- The CLI asks for long files in chunks from the first write. It can append
  to a file it just created without rereading every previous chunk. File searches
  can target a single file or directory.

- The terminal shows line counts for writes and keeps command output and diffs
  in `/steps`. Wrapped errors stay indented. Clicking a shortened command no
  longer opens a browser. A gateway error leaves the partial reply visible.
- Completed writes clear stale progress text. Preview details stay in `/steps`
  and errors wrap at word boundaries.
- The CLI distinguishes a sign-out from a changed or unreadable login. It can
  preview a build from its `index.html` and edit a file it just created when
  the file mentions itself. It rejects bulk process stops by name.
- The default text audit report uses terminal outcomes when available. The
  Reddit reader waits before retrying an immediate rate limit and backs off
  for at least 30 seconds if the retry also hits the limit.

- The CLI reports an unfinished request when it runs out of steps, tool calls
  or time. A command alone no longer makes the timeout message claim a file changed.
  One-shot JSON answers include the outcome and a receipt for each tool attempt.
- After a refused local edit, the CLI stops offering commands for that request
  and records any checks it blocks.
- The client uses the configured coding timeout for model calls, within the
  remaining request time. Only the request thread checks for cancellation.
- Choose a 12-hour or 24-hour clock under **Time format** in `/config`.
  The CLI uses 12-hour time by default, including in Usage and saved sessions.
- The CLI no longer shows “Ask Jarvis…” in an empty prompt, even when a menu is open.
- On Linux and macOS, drag across text in a CLI draft to copy it, then type
  or paste to replace it. The purple highlight stays after copying. Backspace
  and Delete remove the selection. Large pastes appear as a single marker
  while Jarvis works.
- Esc keeps your draft without leaving key codes in it when Num Lock or Caps
  Lock is on. When xterm reports Shift+Enter or Alt+Enter separately from
  Enter, Jarvis inserts a line break in drafts and ignores the shortcut in
  approval prompts.
- ACP editors show a short model name and capitalize effort labels. The model
  and effort IDs stay the same.

- In the CLI, Enter now steers a running request. Choose **Enter while working**
  in `/config` to queue instead. Ctrl+Enter or Ctrl+X then Ctrl+S interrupts and
  sends pending messages with your draft. Interrupted commands show as cancelled.
  When you resume interrupted work with saved actions or checks, Jarvis
  reminds you to check for changes.
- Paste images and videos into the CLI with Ctrl+V. Jarvis samples four silent
  frames per clip with FFmpeg. Paste the original file, without symlinks. On Linux and macOS, click web links to open them
  and drag across text to copy it. Jarvis shows the address beside a link
  when its label looks like a different website.

- The CLI can run a follow-up command using earlier command output. Your usual
  shell permissions apply, including session approval and YOLO.

- Jarvis names CLI sessions from the conversation. A name you set with `/rename` wins.
  When you resume a session, saved replies show their original timing and token rate
  when available. On Linux and macOS, scrolling up through a long answer keeps
  the first line of your question in view.
- The CLI can search Reddit by topic, optionally within one subreddit, and read
  archived posts and top comments.
  Tool calls have more space between them. The Status, Config and Usage tabs open
  without the extra line above them.

- Interactive and one-shot CLI sessions now honor locally disabled tools, as editor
  sessions already did. `jarvis tools` omits them.

- Jarvis Web can list project files recursively and reuse reads when it switches
  to Coding. It checks the full path when a file or command names an edit target.
  Exact edits can match escaped markup without changing literal entities. A
  preview now reports visible labels, selection and focus. A passing check on
  another build leaves the original failure open.

- The CLI status line shows used and total RAM and VRAM alongside the percentages.
  The entire reading matches the color of its percentage.
  When an update is ready, the version line shows the current and new builds
  and tells you to restart.

- `jarvis acp` accepts `--coding` and uses the CLI’s thinking effort levels.
  Editors receive the final answer once, including code with angle brackets.
  Threads can open when the editor offers a tool bridge. Jarvis leaves it unused.
  You can approve changes, cancel stalled requests and resume saved threads.
  Jarvis reports sign-in, usage and connection failures separately.

- Jarvis Web has a design guide for new interfaces and redesigns. It checks
  scrolling, focus and layout in a private preview. It keeps reviews in chat,
  reports blocked checks and refuses stale edits. The check for a requested
  change uses a fixed sampling setting to reduce false refusals.
  Commands see a read-only workspace while a replacement awaits review.
  If a restart might repeat an action, Jarvis stops and explains what needs checking.

- Local edits now check the file again before saving. Jarvis can restore its last
  edit while the file still matches. Use `--read-only` for a review without changes.
  Whole-file replacements stop if they copy a line with its angle brackets
  escaped for display. Exact edits preserve intentional HTML entities.
  The CLI has guides for repairs, frontend design, rendered checks and documentation.
  It distinguishes a command’s exit status from an observed browser result.
- Remote updates and deletions use the revision Jarvis read. When another session
  changes the file, Jarvis leaves the newer version in place.
- Resuming a session replaces the open chat with its saved messages. The same
  transcript appears when you start Jarvis with `-r` or `-c`. The picker lists each
  session’s name, last activity and estimated conversation size in tokens.

- The CLI installed from Jarvis Web checks for a newer build when you open
  an interactive chat and every hour afterward.
  Run `jarvis update` to install the same build from Jarvis Web immediately.
  The banner shows the build number, date, model, effort and working directory.
  Scroll with the mouse wheel or Page Up and Page Down while the banner and
  prompt stay in place. Command and edit approvals open above the prompt.

- `/model` and Config list the models available to your account. Command menus
  open above the prompt and keep the session name and status line visible.
- Settings open with the section heading selected. Use the arrow keys to move between headings and items. Enter
  opens a choice and Esc returns. `/options` also opens Config.
- Config now offers choices for effort, wake listening and Spotify. Right opens
  a row and Left returns from the choices. Usage values turn yellow at 80% and red
  at 100%. Config and Usage show shortcut keys in uppercase. The banner divider
  stays full width through menu changes. Message text uses the terminal foreground
  and the session name uses the prompt line colour at full intensity.
- Text chat starts faster and Esc closes menus sooner. Jarvis shows finished
  replies without waiting for the next spinner update. Long code previews and
  tool results take less time to draw.
- Redirected terminal output stays plain even when the environment forces colour.
- One command on the desktop **CLI & ACP** page installs both clients from the site
  and starts sign-in. Run `jarvis` in a project folder or use `jarvis acp` in an editor.
- Editors can now cancel a running prompt and see which target a tool is using.
- The terminal keeps listening while Usage loads. The command menu stays open
  when you type a full command or delete a letter. Shift+Tab sits beside the mode.
- Terminal replies stream below the message in place of the Thinking indicator.
  A chevron marks your message and a dot marks the reply. Replies end with the local time, duration and generation
  speed when available. Use `/steps` for tool results and `/context` for token counts.
  While Jarvis works, Enter queues a follow-up and Ctrl+S steers the current request.
- An approval shortcut selects an action. Press Enter to confirm. Starting or
  resuming a session and changing modes drop any standing shell approval.
- The gateway distinguishes unreadable pages, missing Reddit threads and busy
  archives. For an unavailable Reddit page the CLI can offer indexed snippets.
- The terminal pins the input between two lines at the bottom. The top line shows
  a name from the first request, up to 40 terminal cells. Use `/rename` to change it
  and `jarvis -r` to pick a session. Settings support Page Up, Page Down, Home and End.
- `jarvis uninstall --yes` keeps sessions unless you add `--purge-state`.
  One-shot requests now report model failures with a nonzero exit code. The CLI
  accepts piped requests and reports invalid options, paths and config without a traceback.

- Terminal chat prints the welcome banner once, keeps the draft visible in short
  windows and displays voice notices clear of the input. Arrow keys during a reply
  no longer cancel it or insert escape codes into the draft.
- The terminal shows system load, local test summaries and GitHub Actions status for
  the current commit in trusted GitHub projects. Open `/status` for details.
- CLI guidance explains when to use project documentation and installed commands
  to complete a task under the selected permissions.

- Terminal chat groups Status, Config and Usage in one keyboard-controlled panel.
  Usage shows token and transfer meters with local reset times.

- The gateway now maps CLI effort to the active model’s supported levels, so high selects
  its strongest setting. The CLI respects the configured coding temperature.

- For a simple web lookup, the CLI now asks the model to report stale results and use
  relevant links before searching again. Multi-part research can still use several queries.
  Coding guidance now asks the model to check each term in a formula against small examples.

- The CLI searches and reads public pages through the signed-in gateway. It uses coding
  budgets by default, can edit a unique passage and reads only Jarvis’s own instruction files.

- `jarvis -p` respects `--effort`. The CLI now uses the served context window and the
  configured chat limits. By default, five minutes of inactivity no longer clears the chat.

- Terminal chat keeps the draft and permission mode visible when you resize the window.
  Suggestions appear above the prompt. Open `/config` to search settings and session details.

- Wake listening starts even when the gateway sends its ready message in the same
  packet as the WebSocket handshake.
- The prompt shows how to cycle permissions when space allows. Live steps name the
  action, and approval prompts separate commands from the choices.
- Plain terminal approvals preserve literal brackets in commands.
- The inline prompt grows with your draft. File reads show a line count, and command
  approvals show the command with Deny selected. Ask mode covers remote edits too.
- The gateway client can answer directly without calling a tool first.
- Run `jarvis` for inline terminal chat or `jarvis -p` for one request. The client uses the
  gateway for model calls, editor sessions, speech and your Jarvis Web Spotify grant.
  Sessions with a custom input function also run without a Windows console.
- Set the login address with `jarvis server URL` or restore the release default with
  `jarvis server --reset`. Login still requires device approval in the browser.
- Use `jarvisctl` for Omarchy services, direct Strata requests and web administration.
  `jarvisctl migrate-paths` copies existing host settings into the new host folders.
- Hands-free listening in the browser and terminal sends speech bursts to the server
  for wake detection. Private wake models stay on the host.
- Model facilitation, thinking budgets, context use, and Jarvis Web parity:
  - Thinking budgets now scale cleanly across efforts (`low` at `thinking_tokens`, `medium` halfway, `high` at
    `thinking_raised_tokens`), raising chat defaults (`1024` / `4096`) and coding chat high (`8192`) so
    higher efforts are never choked at the `low` cap.
  - Multi-step turns now keep `reasoning_content` on assistant tool-call messages within the active turn (preserving
    interleaved thinking and Strata's KV cache continuation) while stripping it when saving turns to memory and
    reclaiming old intra-turn thoughts before clearing tool results.
  - Token-ratio calibration (`Agent._calibrate`) now calibrates downward as well as upward (with a 5% cushion and
    0.65 floor) and scales real-token answer headroom consistently, unlocking the full configured context window.
  - Shape-specific Strata engines declaring `strata-vision-hip` now keep their own versioned picture reader
    instead of falling back to an older generic engine, and switching modes no longer restarts Strata when only
    the profile's fallback `reasoning_budget_tokens` differs.
  - Supplied `model_client` instances (including Jarvis Web) now apply coding mode's `request_timeout_s` and
    sampling settings instead of timing out at the normal 120 s limit.
  - Jarvis Web sandboxed turns no longer truncate history at 32,000 characters, persist cross-turn conversation
    summaries per chat in SQLite, forward host thinking/reply/tool/memory/format budgets and `logit_bias` to
    workers, preserve coding mode's effort floor when the UI slider is at default `low`, keep `ledger` and
    `thorough` across checkpoint restarts, raise the displayed thought cap to 32,000 characters, and stop
    double-adding `thinking.tokens` to `max_tokens` in preview mode.

### Added

- Owners can reset usage for one account or everyone in **Whitelist & users > Accounts**.
  Select one counter or all four. The server commands `--reset-usage ACCOUNT` and
  `--reset-all-usage` reset all four. Each reset keeps the account's tier, pause and usage history.

- Isolated cross-platform tester distribution (`tools/build_tester.py`, `tools/check_tester_build.py`),
  one-line install scripts (`scripts/install-tester.sh` for Linux/macOS, `scripts/install-tester.ps1`
  for Windows), cross-OS file/lock compatibility (`src/jarvis/posixutil.py`), and the GitHub release
  workflow (`.github/workflows/release.yml`) baking `TESTER_SERVER_URL` at release time. The tester
  chat uses the system monotonic clock on Windows and macOS and counts suspend time on Linux. The tester
  wheel strips every owner-only module, heavy dependency and owner command, verified by the isolation check.

- Tester remote CLI mode (ADR 0061): `jarvis login`, `jarvis logout`, `jarvis trust` (`--remove`),
  `jarvis usage`, and `/usage` in chat. Signed-in testers send only model calls, usage queries, and
  optional remote workspace/artifact operations to the gateway while tools, folder trust, per-command
  shell approval (`y`/`a`/`n`), written-file size notices, `--yolo` (with warning and audit logging),
  180-second command timeout, and local chat history stay on the tester's computer. Token refresh
  rotates atomically, 80% warnings surface once per window, and HTTP 429 limit refusals are never
  retried and format reset times in local clock time. Trust listings and folder audit entries mask named
  credentials. Workspace ZIPs omit filenames with Windows path separators or colons.

- Workspace artifacts (`artifact_create`, `artifact_update`, `artifact_list`, `artifact_delete`), saved sorted
  under `artifacts/<category>/` (`research`, `plans`, `code`, `html`, `notes`) and used by default for research
  and plans in chat. Jarvis web adds an **Artifacts** tab with markdown, sandboxed HTML and code preview,
  inline owner editing, and per-artifact sharing (`private`, `public` link `/a/<id>`, or per-artifact
  `whitelist` of Google emails or Discord IDs with isolated view-only sign-in separate from Jarvis web approval).
  Jarvis checks titles and paths before letting outside text influence which artifact it writes or replaces.

- Hourly workspace transfer limits per account (`[testers]`, default 2 GB/hour for uploads plus what
  Jarvis writes into the workspace, 10 GB/hour for downloads; T0 unlimited), shown as bars in **Profile
  settings > Usage** and **Whitelist & users > Accounts**. Signed-in computers can also list, read,
  create, update, rename, download and delete files in their own workspace through `/gateway/v1/workspace/`,
  enforced on the server with bearer-token auth and the same transfer limits.

- The web chat's **Profile settings > Usage** shows your own use of the five-hour and weekly limits,
  and owners get an **Accounts** list under **Whitelist & users** to change an account's tier, reset its
  use or pause it, each change recorded. A paused account's web chat is refused
  too. `python -m jarvis.webchat --usage` prints every account's use and Strata's cache hit rate.

- The web chat has a gateway for testers' computers (ADR 0061): `/gateway/v1/chat/completions`,
  `/gateway/v1/models` and `/gateway/v1/usage` take a computer's access token and forward its calls to Strata
  with the owner's key, which never leaves the owner's PC. Each account has a tier (T0 to T3, set with
  `--tier`) with a five-hour and a weekly token limit (`[testers]`), shared by the web chat and the CLI:
  over a limit a call is refused with the time it resets, and at 80 % a warning is sent. The gateway keeps
  token counts only, never conversation text.

- A tester's computer can be signed in to the web chat with the device grant (ADR 0061): `/device/start`
  and `/device/token` give `jarvis login` an hour's access token and a thirty-day refresh token,
  replaced on every use, once the tester allows the code on the web chat's `/device` page.
  **Connections > Devices** lists and signs out an account's computers. A refresh token used twice
  signs its computer out. Only digests of codes and tokens are kept.

- Local Pocket TTS (`english_2026-04`, CC-BY-4.0) ONNX speech engine (`src/jarvis/pockettts.py`, ADR 0060):
  zero new Python dependencies (pure-Python SentencePiece Unigram Viterbi tokenizer, mixed-precision ONNX
  Runtime, cached Flow-LM KV voice prefill, compact `float16` `.npz` voice archives). Configured under
  `[audio.pockettts.voices.<name>]`, wired across `jarvis voice`, `set_voice`, `jarvis doctor` (with SHA-256
  pins in `src/jarvis/models.py`), `voicefallback` (English with automatic BlueTTS fallback for Hebrew),
  the web chat catalogue and live `/api/voice-preview`, `tools/get_speech_tools.py --only pockettts`, and
  `tools/voice_clone.py --engine pockettts`.
- BlueTTS v3 smoothness refinements: fixed the English RP `_HAPPY_I` diphthong bug (preserving `/aɪ eɪ ɔɪ/`),
  mapped RP `ɐ → ə`, split English `-ts` affricates, added 6 ms raised-cosine chunk fades, auto-selected FP32
  `vector_estimator.onnx` when present, and tuned `jarvis.cloning` utterance splitting, `HNR`/naturalness
  weights, manifold regularization, and studio-anchored `style_dp`.
- BlueTTS v3 inference now supports per-voice rising CFG schedules (`cfg_schedule`), sway sampling (`sway`), and
  cleaner English espeak-ng IPA normalization (removing spurious trailing `ʲ` and mapping word-final RP `ɪ` to `i`).
  `jarvis.cloning` and `tools/voice_clone.py` upgrade to full 144-frame (`10.03 s`) natural-pause reference encoding
  with 15 ms cosine splice fades and `-20 dBFS` levelling, multi-model consensus speaker filtering, curated quality
  ranking, batched two-stage CMA-ES with an orthonormal acoustic-tangent manifold basis, 50-token and `style_dp`
  cadence refinement, and acoustic fidelity reporting (`F0`, `F0 IQR`, `LTAS`), documented in
  `docs/playbook/voice-cloning.md`.

- Local BlueTTS v3 voice files can be added under `[audio.bluetts.voices.<name>]` (ADR 0059, amended 2026-12-13),
  with optional accent (`espeak_voice`, such as `en-gb-x-rp` for British English) and loudness trim (`gain_db`).
  They appear in `jarvis voice`, `set_voice` and the web chat's voice list, where the Play button previews them.
  `tools/voice_clone.py` can split long recordings on pauses (`--split`), mix archives with different sample rates,
  pick an English accent (`--accent`), guard `--fit` against misheard words (`--check-words`), record the voice's
  loudness trim, and score a built voice on one take per sentence (`eval`).
- The noise behind your speech is turned down before it is transcribed (`audio.clean_speech`, ADR 0059), once its model
  is fetched with `uv run tools/get_speech_tools.py --only clean`. In a noisy room Whisper got a fifth fewer words wrong;
  in a quiet one nothing changes. It takes about 0.1 s per second of speech. In the web chat it replaces the
  browser's own noise removal, which made Whisper and the wake word hear less in a noisy room. `tools/voice_clone.py`, for the maintainer,
  makes a BlueTTS voice from recordings of a person who agreed to it, and no part of Jarvis uses such a voice.

- Speech can be transcribed by another machine of yours (`audio.speech_server`, ADR 0057): a Whisper server
  that keeps its model loaded on its own graphics card, reached over Tailscale. Spoken requests, PC audio, the
  web chat's microphone and the sound of videos go to it, so transcribing takes nothing from the local model on
  this PC, and a short request is transcribed in about 0.4 s. Nothing is transcribed while that machine does not
  answer. `deploy/speech/jarvis-speech.service` is the unit for it, `docs/speech-server.md` its setup, and
  `jarvis doctor` says whether it answers. It runs Whisper `large-v3`, compressed and with beam search, which
  hears artist names better than turbo (475 of 770 against 444), and takes about 2 GiB of graphics memory. A
  recording of more than half a minute, such as a video's sound, is sent in parts, so the words at the end of each
  half minute are no longer lost.

- The web chat shows your words in the message box while you dictate, with a speech server set, for up to five
  minutes instead of one. An edit made meanwhile is kept, and sending finishes the dictation first (ADR 0058).

- Jarvis's pronouns match its voice, in written and spoken replies: she/her in a female voice, he/him in a male
  one, with the matching forms in languages whose words show the speaker's gender. An RVC voice can be given a `gender` for this.

- Hands-free listening in the web chat: the ear button has the page wait for your wake words, then sends what you
  say to the open chat, or to a new one, and speaks the reply. The wake word runs in the browser, so nothing is
  sent or kept before it is heard, and only the microphone is used. Everyone must accept the updated terms of use.

- The Omarchy plugin's panel mutes the microphone and PC audio, each with its own switch at the bottom of Setup
  (keys `m` and `a`). PC audio's switch also turns listening to it on when it was never on, which restarts Jarvis.
  `jarvis pc-audio on` lifts a mute kept from before.
  A mute stops Jarvis hearing that input and nothing else: the model stays loaded, and the other input,
  reminders, announcements and the chat go on. A pause also frees the model. A muted microphone is closed.
  The mutes outlast a restart, and the control socket takes them as `mute_mic`, `unmute_mic`, `mute_pc` and
  `unmute_pc`, with `mic_muted`, `pc_muted` and `hears_pc` in its status.

- The Omarchy plugin runs Jarvis's checks every minute in the background, at the lowest priority, so the
  panel shows a recent result when it opens. They are the new `jarvis doctor --quick`: the same checks,
  without hashing the model files or looking for updates. The button still runs them in full.

- `open_app` opens games installed through Steam by their name ("launch Hades"), started as
  Steam's own links do. Jarvis reads them from Steam's library files; Steam's tools such as Proton
  are left out, and a launcher shortcut of the same name still wins (ADR 0054).

- An Omarchy shell plugin, `omarchy-plugin/nectura.jarvis`, replaces the bar's command module: the
  icon now changes the moment Jarvis starts listening, thinking or speaking, and a panel pauses or
  resumes it, hushes it, opens the chat or the log, shows the reminders and alerts it said, the state of
  each service (voice service, microphone, model server, web chat, automatic updates) with a button
  that runs `jarvis doctor`, switches the mode, the voice and the speed (the defaults marked), and
  starts, restarts or stops it. Link it into `~/.config/omarchy/plugins/` ([configuration](docs/configuration.md#the-omarchy-bar-plugin));
  the old `tools/bar_status.py` and its `jarvis-status` link are gone, so remove that bar entry.
  `tools/plugin_preview.py` captures the plugin in each state without touching the desktop.

- The control socket's `subscribe` takes `"status": true` and then streams the status as it changes,
  rung by the voice loop, a pause or resume and a model load or unload, instead of being polled. A
  quiet stream says `{"alive": true}` every 30 s, so a follower can tell a hung Jarvis. The
  status also says the mode (`normal` or `coding`), and `jarvis --agent speed` and `--agent voice` say
  which speed and voice are the defaults.

- `[research] read_first`: how many of its top results a web search reads when the model does
  not say (0 to 3; 0, as before, by default).

- Jarvis can work for hours in the written channels (desktop chat, ACP, the web chat). Coding mode and a
  thorough written research request now run up to four hours (`[coding.chat] max_seconds`, `[chat]
  thorough_seconds`, settable up to 24 hours); time is their ceiling, and the step, tool-call and
  look-up caps no longer end them first. A new guard, `no_progress_calls` (default 12), ends a run whose
  last model calls brought nothing new (no new successful call, no change to the todo list) with a
  report of what is done and what is left. When a long run outgrows the model's window, old call
  arguments are cut like old results, then the work so far is summarised and the run goes on by itself,
  any number of times, keeping your words, the todo list, what it read and where from. The web chat
  offers the todo list too, and the prompts ask for one on multi-step work. Front ends get hooks for
  the context size, compactions, the model's turn and checkpoints a restarted process can resume from.
  The spoken channel keeps its short limits.

- The web chat page follows a long run. A run goes on when the tab closes or the phone sleeps: the
  page asks for it again from the last event it saw, and opening the chat shows `Working, 42 min`
  and follows it; Stop still works. The working line now says what is waited for ("Waiting for the
  model: Jarvis is finishing a step for someone else"), your queued messages say when they send
  ("Sends when Jarvis finishes"), and in another chat of the same profile a line names the chat
  where Jarvis works, with a link and Stop; what you type there sends itself when the run ends.
  The context meter moves while Jarvis writes and drops at a compaction, which the step log notes
  in one line. The run's todo list shows as a checklist, and a long step log folds older steps into
  groups so it stays fast.

- A web chat request is a run the server owns, so Jarvis can work for hours: it goes on when the
  tab is closed or the phone sleeps, and the page joins it again with `POST /api/run/follow` from
  the last event it read. Every event is numbered, kept in memory and in a file under the service's
  state folder, and the chat load and `/api/me` say when a run is going on. The model is held one
  call at a time, so other profiles' requests are answered between a long run's calls, and the
  page hears when the run waits for its turn (`model_wait`). The meter (`context`), compactions
  (`compacted`) and the todo list (`todos`, saved with the reply) reach the page while the run
  works. The web chat runs under the configured `[chat]` and `[coding.chat]` budgets instead of
  fixed 90 and 170 seconds, and one shell command may run 180 seconds (`--command-seconds`). On
  SIGTERM the service sets running runs aside and resumes them by itself at the next start. A
  message to another chat of a profile that is working is refused until that run ends. A long
  run's step log is bounded by size, not cut at 96 steps.

- The web chat has no **Coding** switch any more (ADR 0051): Jarvis moves a chat into coding mode by
  itself when a request is programming work, and back once the conversation has moved on. Each chat
  keeps its own mode, and a new chat starts in normal mode; the header shows a **Coding** mark while
  the open chat is in coding mode. The workspace shell is there only in coding mode, and Spotify now
  stays available in it. `[coding.chat] auto = false` keeps every chat in normal mode.

- The web chat's Accessibility settings have a **Time format**: 12-hour (`4:54 PM`, the default) or
  24-hour (`16:54`). The times beside your messages, and their full date on hover, always name the
  clock: in many locales they read `4:54` before, with nothing to tell morning from evening.

- Song lyrics and poems in the web chat show as a lyric sheet with the song's title. Each section's
  name is a small label, the chorus is marked by a rule at its start, and asides in parentheses are
  muted. The sheet has its own Copy button. The model writes them in a `lyrics` block; lyrics it
  writes as Markdown, with section names in brackets, bold or parentheses, get the same sheet.

- Jarvis can watch a video (`watch_video`, #112): a web address (YouTube and the other sites yt-dlp
  reads) or a video file on the PC. The model gets what it says, as a transcript marked every minute,
  several frames it sees as pictures (8 by default, up to 16, at 720p), and its facts (length, cuts
  between shots, and for a link the title, channel, upload date and counts). Up to an hour at a time;
  `start` and `end` pick a part of a longer one. A link is admitted as `web_read` admits one and
  downloaded at 720p in `media_download`'s sandbox; FFmpeg reads the video in a sandbox with no
  network; Voxtype transcribes it on the speech engine's own settings, detecting its language. A
  ten-minute video took 21.5 s from a file on this PC. The web chat has it too: a link, or a video
  in the profile's workspace, watched by the server for the worker, whose sandbox has no speech
  engine or graphics card. One video at a time across the PC; a reply watches at most three, and
  the owner's `deny` for `watch_video` holds there too.
  - Only the owner's own request starts a watch: a request heard only in PC audio needs their grant.
  - A video file is opened once without following a link (a hard link is refused) and handed to
    FFmpeg's sandbox open, so a file swapped in after the check is never the one read.
  - When YouTube's bot check refuses a link, Jarvis asks once more as players that need no
    proof-of-origin token. In a test that forced the check on the first try, the second try fetched
    a ten-minute video in 41 s.

- The model can look at pictures from the web itself (`see_pictures`): a picture's address, all the
  pictures of a page (by its address or a search result), or the `image_id`s `image_search` and
  `web_read` listed, up to eight at once. `web_read` now lists every picture a page shows (up to 12,
  hidden ones, icons and tracking pixels left out), not only its own, and in every channel.

- Web chats quiet for seven days are compressed and restored on demand: the transcript with
  Zstandard, the recordings to Opus at 32 kbit/s (about a twelfth of a WAV), by FFmpeg when it is
  installed. Jarvis reads a compressed transcript as it is; opening the chat restores the
  transcript, and playing a reply restores that one recording. Nothing is deleted for being old.

- The web chat has a copy button under each message you sent, not only under Jarvis's replies,
  beside when you sent it (`6:45 AM`, `Yesterday 6:45 AM`, then the date). Send times are kept
  with each saved turn from now on. Each reply’s copy and playback buttons sit once, at its bottom left, followed by its timing. The
  thinking and timing lines read in the reply's language, in 13 languages, with durations in that
  language's units (spelled out in Hebrew and Arabic: `הושלם תוך 4.35 שניות`).

- Where the browser is offered (the chat, by default), `web_read` reads a page it found no text on,
  one built by scripts, in a headless browser of its own that closes right after (#164), and says so.
  A site that refuses the browser stays refused, and nothing hides what the browser is. Pages that
  answered 403 are not tried: the browser was refused too by eight of nine such sites, at about 2.5 s
  and 0.7 GiB each.

- A web search can read its first results too (`web_search`'s `read`, 1 to 3, #163): their pages are
  read side by side and their best parts come back with the list, after 2.5 s at most, so a question
  the snippets don't answer takes one model call fewer. The research skill also tells the model to
  make the searches and reads that don't depend on each other in one reply, where they already ran
  side by side.

- A long web page gives the model its parts that best match the search that found it, in page
  order, instead of only its start (#163), so an answer further down a page is read. A web search
  also reads its first two results' pages while the model reads the results, so the read that
  usually follows needs no wait (`[research] read_ahead`, 0 to 3, `0` turns it off).

- A web, picture or Reddit search is no longer sent when its query holds something shaped like a key,
  a token or a card number, and, once outside text is in the conversation, an e-mail address, a phone
  number, an address on this PC or a private network, the owner's own details, or 20 characters or more of
  a long-term memory word for word that the owner didn't say in the request (#162). The model is told why
  and searches again without it.

- A web search passes SearXNG's direct answers (an answer box or an infobox) to the model before
  the results, so a question they settle needs no page read. Each search logs which engines gave
  results and which did not answer, by name only.

- `web_read` reads more pages that a plain fetch left empty (#164). It now asks sites for Markdown first
  (`Accept: text/markdown, text/html;q=0.9, text/plain;q=0.8`); a site that answers with Markdown, such as
  one behind Cloudflare's "Markdown for Agents", gives its text as it is (less its HTML comments and any
  text its raw HTML hides), with the first `# ` heading as the title, and every other site answers as
  before. When a page has no text to extract, Jarvis reads the page's structured data before giving
  up: its JSON-LD (the headline, description and text of articles, products, recipes, events and FAQs)
  and the long sentences in a Next.js page's data. Both are bounded (size, depth, number of items and
  text) and read as data, never run. A page with neither still fails with "no readable text".

- Web chat can steer a reply and queue messages while Jarvis works. Enter adds your words to
  the reply: Jarvis reads them before its next step, and they are saved with your message.
  Ctrl+Enter queues a message to send once the reply finishes. Queued messages go one at a time,
  in order, and each can be sent at once, edited in its row (Enter saves it where it is, Esc
  cancels) or removed, with **Undo** for a few seconds. A long message shows two lines and all of
  its words on hover, and screen readers hear each change to the queue. Steering used to stop the
  reply and send your words as a new request; a steer that arrives too late now waits first in the queue. A
  **thinking effort** slider beside the message box (Off, Low, Medium, High) sets how hard Jarvis
  thinks in that chat. Each chat keeps its own effort; new chats start at Low, the quickest
  level in a measurement on the running model, with none more accurate. A failed stop or queue
  action now says what is left and what to do (`Could not stop the reply. It is still running:
  press Stop again.`, `No connection. Your message is still in the box.`) instead of "under
  maintenance", and focus stays in the box when a new chat's first message opens the conversation.

- Each web chat workspace has its own `/tmp` for Coding commands, kept on the workspace's disk image
  instead of a 64 MiB in-memory folder that vanished after every command. Files there last from one
  command to the next; what goes unused for a day is cleared, then the oldest while it holds more
  than 2 GiB. The Files tab, edits and downloads leave it out.

- Web chat shows each step of a reply as a coding agent's log does: one line per call with the
  tool, its argument, the time it took and its result, and the model's thinking with how long it
  took. Each step opens to its full arguments and result, scrolling when long, and is saved with
  the chat (ADR 0049). This replaces the Thinking phases and the Activity summary. Secrets, home
  folders, Jarvis's own folders and keys, and internal addresses are masked in every step, and the
  working line shows how long Jarvis has been thinking. When the model or the backend can't be
  reached, the web chat says Jarvis is temporarily under maintenance.
- New browser chats get a short title after the first reply. Rename any saved chat from the
  sidebar without changing its messages or order.

- Local Hebrew and multilingual speech via BlueTTS v3 ONNX (`bluetts:<name>` voices in
  `src/jarvis/bluetts.py`, `src/jarvis/voices.py`, `src/jarvis/audio/speaker.py`, `jarvis doctor`,
  `src/jarvis/models.py` and `src/jarvis/webchat/`) with lazy-loaded RenikudPlus int8 Hebrew G2P
  (vendored MIT `src/jarvis/vendor/renikud_onnx.py`), zero new Python dependencies, per-voice
  loudness matching against Kokoro, automatic gender-matched language fallback
  (`src/jarvis/voicefallback.py`), and a dedicated **Voices** tab in Jarvis Web with live audio
  previews, primary/fallback slots, model and gender filters, and a sticky save bar.

### Changed

- The web chat's diagnostics show the speech server's model as the speech-to-text model and name
  the spoken replies row Speech. The server's model is named in the new `audio.speech_server_model`.

- Dependencies moved to their latest releases: `aioquic` 1.9.3, `livekit-wakeword` 2.1.4 (the version that trains wake
  models), `piper-tts` 1.9.0 (Jarvis imports it as `piper_tts` now, the package's new name), and `coverage` and
  `hypothesis` for the tests.

- A microphone request is yours whatever else plays when no echo check can run (`audio.listen_to_pc` off, or PC
  audio muted): serious actions and downloads are no longer refused because music or a video plays, and the
  `unchecked_audio` mark is gone from the audit log. A voice from your speakers that says the wake word is then
  obeyed; `audio.listen_to_pc` on keeps the check (ADR 0056).
- `open_app` opens on workspace 1 when the owner names no workspace, instead of asking where.
- `pc_window` and `pc_window_close` take the program's name: a program with one window open is
  changed or closed in one call, with no window list first. A number from `pc_windows` still names
  one of several windows.
- Moving a fullscreen window on the owner's own request is done in one call: it is taken out of
  fullscreen, moved and made fullscreen again. A schedule, PC audio or a request PC audio played
  over still cannot move one.
- The prompt tells the model to act rather than ask whether to (a step a request needs first
  included), to read a spoken request as most likely said when a word was misheard, to convert a
  time given in another zone before comparing it, and to give a refusal's reason as the tool said
  it. `think_harder` is no longer for working out what a short or misheard request means.
- The web chat's thinking effort is a button beside the message box (its level as three bars and a
  name, Med for Medium, the same width at every level) that opens a small panel above it with a
  slider from Off to High. The slider's track is cut into three segments that light up to the level,
  like the button's bars, with the level names under its stops (each one click) and, under a rule,
  one line on what the current level does, so the panel keeps its size at every level. It replaces
  a full-width panel that pushed into the page. The panel opens with the slider in focus: the arrow
  keys, Home and End set the level, and Enter, Escape or a click on the button closes it, also in
  a browser that dismisses the panel as the click begins. On a phone it sits on the message
  box, as wide as the box; it scrolls when it does not fit above the button, and in a window under 30rem
  tall it drops the line. The button and panel stay left to right in a right-to-left message. The
  context meter says "Context" rather than "Ctx".

- The web chat's update notice floats under the header instead of pushing the page down, and says
  "A new version is ready." Screen readers announce it, and its **Reload** puts back the message
  being written, attached images included.

- Jarvis reads and opens any public web address, not only one a search returned or you wrote
  (ADR 0053): `web_read`, `browser_open`, `see_pictures` and `open_url` no longer answer "that
  address came from neither a search in this conversation nor the owner", and `reddit_read` reads
  any Reddit thread by its post id. Connections still reach only public addresses on ports 80 and
  443, a result number still names only what a search listed, and a picture id must still be one a
  search or page listed.

- Pictures are read at a budget of 4,096 image tokens on the card's picture reader by default
  (#160): Jarvis now writes the budget into the Strata profile itself, and sends a picture at up to
  2,560 pixels (a 1440p screenshot at its own size) instead of 1,568. Measured on a set of eight
  drawn pictures (`tools/picture_bench.py`): 300 tokens, the old budget, read none of the
  screenshots with 13- or 14-pixel text; 4,096 on the card read all 24 runs right, about 8 s for a
  full screenshot. `strata.picture_reader = "cpu"` keeps the reader in RAM. A conversation now
  counts each picture by its size, not as the whole budget.

- A model call that thinks samples as the model's card says for thinking (Qwen4: temperature 1.0, top-p
  0.95, top-k 20) instead of at `model.temperature`, which now applies only to calls that do not think
  (#159). The new `model.thinking_temperature` sets another; `coding.temperature` sets both in coding mode,
  and `jarvis doctor` warns when a thinking call would be decoded greedily. Measured on the chat's held-out
  tool cases at `low`, the two were equal in accuracy, speed and length (`docs/models.md`).

- **Play** under a web chat reply starts at once, even while the reply is still being spoken:
  the sentences spoken so far play first, then each as it is spoken (`/api/speak` with
  `stream: true`). Before, it waited for the whole recording, which on a long reply took up to
  half a minute after the text was done; measured with the Kokoro voice, the first sound now
  comes with no wait after the text ends, where the whole recording took 1.1 s for a short reply
  and 9.7 s for a 3,600-character one. A kept reply still plays whole, so a phone keeps playing
  it with its screen locked.

- SearXNG runs the 2026.12.6 image, which fixes the language header its requests sent and with it
  most of the engines' refusals. DuckDuckGo is on again beside Yahoo and Yandex. Wikipedia,
  Wikidata and OpenStreetMap now start only with a contact address, which SearXNG sends them in its
  User-Agent: set `SEARXNG_CONTACT_URL` in `deploy/searxng/.env` (any address that names no one).
  Recreate the container to take it:
  `docker compose -f deploy/searxng/compose.yaml up -d`.

- Reading Reddit threads is gentler on the Arctic Shift archive and faster on a second read (#164).
  Requests to the archive start at least half a second apart, however many threads are read at once, and
  wait for the reset when the archive says its limit is used up (at most three seconds; a longer one is
  met as a busy answer, as before). A thread's post and comments are kept for 30 minutes (64 of each at
  most), so asking about the same thread again makes no request. A thread is still read with one
  comment-tree request.

- Each thinking effort reaches the model as one of its own (#158). The owner still picks `none`, `low`,
  `medium` or `high`; the client reads the model's efforts from the chat template its run config names and
  sends the three thinking ones as its least, middle and most. On Qwen4 `medium` now runs as `high` and
  `high` as `xhigh`, which could not be reached before (Strata sent both as `high`). `jarvis doctor` says how
  they run; a model whose template names no efforts gets the words as they are.
- The shipped defaults now match the reference setup. Settings that changed: `model.temperature`
  0.7; `agent.max_steps` 16, `max_tool_calls` 24, `memory_tokens` 12000;
  `chat.verbosity` `steps`; `coding.chat.memory_tokens` 40000; `coding.context` 49152,
  `vram_reserve_mib` 4096 and `memory_max` 44G; `strata.reasoning_budget_tokens` 4096, `memory_max`
  44G, `vram_reserve_mib` 4096, `conversation_cache_mib` 16384, `conversation_cache_slots` 32,
  `conversation_cache_min_tokens` 2048; `audio.transcribe_engine`
  `whisper`, `transcribe_model` `large-v3-turbo` and `pc_audio_recall_s` 10 (it acts only with
  `audio.listen_to_pc` on, which stays off, as do `keep_wake_clips` and `keep_request_audio`).
  One default widens access, so check it: `files.read_roots` and `write_roots` are the whole PC
  (`/`; keys, tokens, logins, Jarvis's own state and hidden files stay shut). A file that sets a key
  keeps its value; a key left out takes the new one. To narrow the roots, set them in `config.toml`.
- The web chat's phone tab bar marks the current tab with one fill behind its icon and label, as
  the desktop tabs do, instead of a pill behind the icon alone.
- Web chat speaks every reply in the background while its text streams and keeps the recording
  with the chat, so **Play** starts at once, with **Speak replies** off too. Playing a reply before
  that work ends waits for it rather than speaking it twice. A reply played in another voice is
  spoken then and kept beside the first. The model is free for the next request as soon as the text
  is done, even while the reply is still being spoken, and a page closed mid-reply no longer stops
  its recording from being kept.
- Web chat's header shows a **Diagnostics** button with a green dot while Jarvis is ready and a
  grey one otherwise, in place of the lone status dot. On phones the mode chips above the message
  box and the dot on **Chat options** are gone; the Coding and spoken-reply switches stay in
  **Chat options**.
- Web chat no longer shows a status line under the send button; screen readers still hear it, and
  the step log shows what Jarvis is doing. The working line reads "Thinking…" beside its timer.
- Jarvis keeps a lasting fact you tell it in passing (a name, a move, a plan) in long-term memory without
  being asked, and still keeps nothing for a passing remark, someone else's text or a fact it already has
  (ADR 0040, amended). Standing rules for how it answers still go to the instructions.

- Copy and playback are icon buttons beside the Jarvis name and at the right of the timing line.
  The timing line shows a compact time like “Done in 4m 20s”, followed by generation speed in TPS.

### Removed

- The voice service no longer listens to PC audio, so the panel's switch for it and `jarvisctl pc-audio` are gone. The
  people in a call talk to `jarvis --pc-audio` in the terminal client instead. The old command says so, exits 2 and
  changes nothing.
- Gone with the listener: its recorders, its own wake word, the names it called a caller by and the
  recording of PC audio into the voice library. Recordings an earlier release made there are still read.
- Jarvis can no longer listen to the PC's sound for you (`pc_audio_listen`), and callers can no longer be given your
  tools. The settings `audio.listen_to_pc`, `audio.pc_audio_apps`, `audio.pc_audio_name`, `audio.pc_audio_recall_s` and
  `spotify.playlist_changes_by_others` are not read any more. A config file that has them still loads, and the log says to remove them.
- The control command `play_song` and the `songs/` folder in the state folder: no front end sent a song to the voice
  service any more. Jarvis sings by voice as before.
- Python's agent loop and its check of tool calls, which `jarvis-tools` replaced. `program`, `engine` and
  `engine_program` under `[agent]` and `gate` under `[tools]` are no longer read; delete them from your settings.
  The voice service and the program that answers now take about 63 MB together when idle, where they took about 73 MB.
- The settings `server` and `start` under `[webchat]`: the program `jarvis-web` alone serves Jarvis Web. A configuration that
  still sets them loads, and `jarvisctl doctor` names them.
- The settings `calculate`, `documents`, `about`, `guides`, `artifacts`, `schedule`, `memory`, `media`, `pc`,
  `commands`, `processes`, `desktop`, `web`, `web_answers` and `switching` under `[tools]`, with the Python code they
  chose. The program `jarvis-tools` does all of that work. A configuration that still has them works and gives a warning
  that names them.
- Python no longer does this work when `jarvis-tools` is missing, was built from other sources or crashes.
  Jarvis then says that it could not do what you asked, or that it may or may not have been done, and does not do it a
  second time. `jarvisctl doctor` names the cause and the repair. A program that crashed five times within a minute, or did
  not start, is tried again a minute later.
- Switching the mode where Jarvis cannot ask the model server whether it answers: when `model.base_url` is an
  `https://` address or has a host name other than `localhost`, or when the file with the key cannot be read. Jarvis
  says so and changes nothing.
- An unescaped `[` within a character class, and the flags `a` and `L`, in the `window` expression of a program under
  `[apps]`. A program whose expression has one of them is not opened.
- `jarvisctl acp`. The terminal client is the one to use in an editor or in T3 Code: `jarvis acp`. A provider in T3 Code
  that starts `jarvisctl acp` has to start `jarvis acp` instead
  ([ADR 0088](docs/adr/0088-the-terminal-client-is-the-only-acp-front.md)). `jarvisctl -p` stays.
- The commands of `jarvisctl` that were written in Python. Its Rust program answers every command, as before; Python is
  started only for the voice, `-p` and Jarvis Web's server
  ([ADR 0082](docs/adr/0082-install-and-update-from-rust.md)).
- Announcements no longer go into T3 Code, and Jarvis never runs its `t3` command or reads its folder. The `[acp]`
  settings are gone, and the host no longer reads `chat.archive_keep`, which only `jarvisctl acp` used. A configuration
  that still has them works and says that they can be removed.
- The conversations that `jarvisctl acp` kept, in `~/.local/state/jarvis-host/acp-sessions/`, are deleted once they are
  older than `privacy.keep_days`, or all at once by `jarvisctl forget --everything`. You may also delete the folder yourself.
- The settings `engine` and `engine_accounts` under `[webchat]`, with the Python worker they chose. The Rust engine
  answers everyone in Jarvis Web. A configuration that still has them works and gives a warning that names them.
- `jarvisctl uninstall` has no `--remove-config`, `--remove-data` and `--remove-models` any more. It never deletes your
  settings, memory, transcripts, recordings, keys, models or voices, and says at the end where they are. With one of the
  old options it stops, exits 2 and removes nothing. `--remove-models` could delete model files of your own that lay in
  Jarvis's model folder.
- `jarvis uninstall` of the terminal client has no `--purge-state` any more, for the same reason. It says where your
  chats, settings and voice detection model are. With the old option it stops, exits 2 and removes nothing.
  With `--agent` it answers `kept`, the folders that stay, in place of `purged`.
- The Python version of the terminal client, with its wheel. The native client replaced it.
- `/trust`, `/steps`, `/sources` and `/recovery` are gone from the interactive CLI. `jarvis trust` still
  manages trusted folders, and Ctrl+O shows each result.
- `/time-format` and `/followups` are settings only. Change them in `/config`.

### Fixed

- Jarvis Web hosts sites that it refused without need: ones with words like "fetch (" or "from 'Bob'" in a text or a
  comment of a script, a `srcset` that holds its pictures, subtitles, and icons or styles whose `rel` is written in another
  way. What is refused is named: a request to a server, or a tag that a site may not have.
- After Jarvis has read a page, a search for a public IP address or an arXiv number is no longer refused as a phone number.
- Jarvis Web knew the files it wrote in a chat only from a summary, so the first summary left older ones out. It also tried
  to summarize the same history with every request after that had failed.
- Jarvis Web summarized a long chat again and again. A summary was lost when its request was stopped or failed, and
  the second summary of a chat was often not kept.
- Jarvis Web was told nothing of its file tools, because their lines in its instructions named other tools.
- A command in the terminal client is over when it is, whatever it started and left running. On Windows Jarvis waited up to
  three minutes for one that had already failed.
- On Windows, commands with PowerShell cmdlets run in PowerShell instead of failing in `cmd.exe`, and Jarvis knows
  which shell its commands run in.
- When a part of a shell script fails and the script still ends with exit 0, Jarvis is told so. After two searches in a row
  that found nothing it is reminded to doubt what it assumed, instead of searching wider.
- Of a long output Jarvis gets the start and the end, how much is missing between them, and a file with all of it.
- The terminal client and Jarvis Web read only the part of a file that they need. `read_file` begins at a line, says how long
  the file is, and gives an outline of a long one with line numbers. It took a line number for a place among the
  characters before, gave text from the wrong place and read the file again. A passage that was read can be changed
  without reading the rest, and what a request was given already is not sent twice.
- The terminal client finds projects, folders and files without being told where they are. A search by name also matches
  folders, begins with what is nearest, goes on to your home folder and the other built-in drives in YOLO and YOLOFR, and
  ends after 5 seconds with what it found and how to go on. It used to walk everything below the open folder,
  caches first, which took very long from a home folder and never found a folder. Searching for text uses several threads.
  Jarvis also knows which drives the PC has, and a request that you stop keeps in mind what it was looking for.
- After a change in a project of yours that has no linter, the terminal client no longer searches for one or tries to
  install one. It says in one sentence that the code was not linted.
- A shared report, plan or site gets the whole window instead of a narrow card, on phones too.
- When Jarvis looks for something in the terminal client that is not there, it stops after a few searches, says where it
  looked and asks, instead of searching on for minutes. A search for text also tells which names hold the words.
- In the terminal client and in Jarvis Web, a check that needs a shell runs, in every permission mode. A command such as
  `cmd /c "build.exe > log.txt 2>&1"` given as a check was refused, and the request ended there. It now runs as a shell
  command, asks for approval as one and does not count as a passed check.
- Jarvis Web works in your workspace without being told to. It refused every file when the check of your words read no
  request for a change in them, as after "sure" to something it had offered. Now it saves files, runs commands with write
  access and hosts sites that only you can open, unless you rule that out. Opening a site to others, and changing one that they
  see, still need your own words.
- Jarvis Web changes a file in your workspace also when a page or search that it read has the words of the file's name. It
  refused that, even for a report it had just made. Asked to make a saved page public, it is now told how to host it.
- Jarvis Web keeps to "no commands" and "no changes" only where you said so. It guessed them from an earlier message, and then
  could do nothing. A step that it was told to prepare first may be tried again after that.
- Jarvis Web no longer calls a site online that you have stopped or whose time ran out. It took its own earlier reply for how
  things are now. It reads now that the link is dead, hosts the same folder again when you ask, and may open the link of the
  chat's own site to check it. A look at a site that is gone no longer keeps the new one from going online.
- A finished site goes online also when the reply offers a correction or an extra that you did not ask for. The check before
  hosting took that for unfinished work. It now also holds back a site that you wanted as a draft or not hosted yet.
- In the web chat, scrolling up from the end no longer jumps back in a window of middling height, nor while a reply is written.
- The model has the same budgets in Jarvis Web as in the terminal client. At **High** a step stopped thinking at 4,096 tokens;
  now it has 8,192, or more where `coding.reasoning_budget_tokens` or a `thinking_raised_tokens` says so. Earlier exchanges may
  take most of the context, as `chat.memory_tokens` says, and no longer 40,000 tokens at most. `chat.reply_tokens`,
  `chat.tool_text_chars` and `coding.chat.tool_text_chars` no longer change what it may write or read there.
- Jarvis Web ends an account's requests, look-ups and calls to the model within a second of its access being taken
  away, also when `jarvisctl` took it, and those of a computer that is signed out. An account has at most six of the
  eight look-ups at once, and what a look-up asks the model counts towards the account's usage. A call that ends so
  before its first word is answered as not started, and what the model did for it counts, too.
- Connecting Spotify shows Spotify's own page for the permission each time.
- "Turn it down" no longer fails now and then because Jarvis looked at what Spotify plays first. Such a look was taken
  for the source of the change. After one, Spotify's volume may now go up or down by at most 30 points in your own
  request. Text from anywhere else still refuses it.
- An answer in Jarvis Web that used no tools ends up to half a second sooner. The server waited for the log of a program
  that it had never started.
- The first web page of a request is read about 0.3 s sooner: what turns pages into text now starts while the page is
  fetched, not after it.
- Jarvis no longer takes the `<` and `>` in a file or page for a mistake to repair. It reads them spelled out as `&lt;`
  and `&gt;`, and is told so now.
- A model server whose engine takes no `logit_bias` and says so in other words than Strata's older engines is asked
  again without it, instead of every request failing.
- An action that broke off on the way is told as uncertain, not as failed, so that nobody asks for it twice unawares.
- What was said in a call stays words from outside for a request that you speak into, and for the reply to one that you
  make right after it.
- The audit log also has a line for a change of mode that Jarvis refused before it tried it.
- A class under `[boundaries.classes]` for a tool that another setting leaves out, such as `pc_shell = "deny"` while
  `[shell]` is off, no longer keeps Jarvis from answering. A name that is no tool's still does.
- Jarvis takes "Found the typo and fixed it." for a report of its own work, as it does "I found the typo and fixed it.",
  and checks that it was done.
- Jarvis Web still lets signed-in people read their chats and delete files when its disk is full. After a minute it had
  refused every request of theirs, because it could not note that they were there.
- The next request of a long chat in Jarvis Web begins with what the model's own count said of its size, not with an
  estimate, so that more or less of the chat is taken along from the start. This is kept until Jarvis Web restarts.
- What the model did for a request counts against the account's limits also when the program that made the reply is lost.
- A site is no longer released with a page that a program was halfway through writing.
- Reading a page no longer fails now and then on a busy PC, for no reason of the page's own.
- With `tools = "routed"`, Jarvis no longer gives up on a tool whose group is not loaded yet: the model is told how to
  load it, instead of that there is no such tool.
- A request goes on after a video that took longer than the request may. Jarvis watched it to the end and then said that
  the request had taken too long.
- With the Rust agent, too, the audit log holds the stock opener and the stock offer that an answer lost.
- The note that an answer reached the most one reply may hold no longer stands inside a block of code that the answer
  was cut in: the block ends first.
- Jarvis still gets a moment to say that a call failed when that was the last thing the request had time for.
- Jarvis finds the system's libraries for what it runs in a sandbox where Debian and Ubuntu keep them, too: the checks and
  page previews of `jarvis`, the requests of Jarvis Web, downloads and videos.
- A request that makes many quick calls ends at its time. Each call gave it a second more, or fifteen after an action, so
  only the number of calls ended it.
- A video right after another one is no longer refused as if the first were still being watched, which happened when
  another program was being started at that moment.
- When the model calls a tool that is not there, it reads Jarvis's answer as Jarvis's own, no longer as text from a web page.
- Jarvis Web shows each look-up with its own time. One beside a slower look-up was shown with the time of the slower.
- The audit log of a Jarvis Web account keeps the words you add while Jarvis works, and says when a request came with
  a picture.
- Several terminal clients that act at once no longer wait for each other's disk when they write the audit log.
- `install.sh --programs` no longer says that nothing changed when a kept build has put other programs in place.
- `jarvisctl` no longer starts a Rust program that prints its version and then hangs or crashes.
- `jarvisctl doctor` says that a newer Strata waits while the model server is off, also before an update was tried,
  and no longer once the server runs again.
- `jarvisctl uninstall` keeps its install record when it cannot look into Jarvis's environment, so that a second
  run still knows what is left.
- Jarvis Web no longer loses an account's look and settings when they are read at the moment they are written
  again.
- With as many notes as Jarvis keeps, asking it to remember one that it has no longer names another note as
  forgotten.
- Finding or listing the running programs no longer waits without end for one that hangs. That one is named and not
  stopped, as nobody can tell what it is.
- With `jarvis --pc-audio`, an echo of Jarvis's own answer no longer opens a new ten seconds for requests without the
  wake word; only the time it left goes on. The mode refuses a session folder that others may write to, and a call in
  which nobody asked anything leaves no file behind.
- A screenshot ends at once when you stop it, also while the clipboard program hangs.
- While the model loads, the working line of Jarvis Web says so instead of "Thinking…". Colour-blind people can tell the
  colours of its charts apart.
- Changing the model's mode no longer says now and then that Jarvis is busy when a request has just ended.
- Jarvis Web no longer says now and then that a request is still running when it has just ended. A request that a restart
  cut waits for as long as the program before takes to stop, instead of being given up after a minute.
- Jarvis Web that cannot start ends at once and is started again, also with speech set up. It took half a minute.
- Who has heard all of a spoken reply from Jarvis Web can ask for the next one at once. Now and then the answer was that
  Jarvis is already speaking.
- `jarvisctl doctor` on a computer with only the model server no longer looks for the programs of Jarvis Web and of the
  tools, which it does not use.
- In Jarvis Web, a chat in which a command had run goes on after a restart of the server or the PC. It could say
  that your isolated workspace was unavailable. A page that comes back in the first moment after a restart now waits
  for the request that goes on, and one that comes back while the server is still stopping is told to ask again.
- A text that the speech service refuses is always told with its reason. When more of it was still on its way, it was said
  that the service had ended.
- `jarvisctl webchat serve` says which setting is wrong when `config.toml` is refused, or that others can read the file
  with the key of the model server, and ends with 2.
- One unreadable certificate among those your system trusts no longer keeps Jarvis from making secure connections.
- After an action that worked and an answer without words, Jarvis on the Rust engine says "Done." again. It said that the
  action did not finish cleanly.
- In Jarvis Web, "make it public" or "take it offline", in any words and language, changes the site whose link the chat
  last gave you. You had to name the site each time. If it is unclear which site you mean, nothing changes and Jarvis
  asks; the title is enough as an answer. A folder that is just called `site` no longer counts as that site's name when you
  say "my recipe site". "Make it public" also needs the name once the chat has worked on something else.
- A reply of Jarvis Web about a plain page that it looked at no longer opens with "Rendered behavior remains unverified"
  and a doubt about its sources. Both stay where they are true: for a page with scripts, controls or further pages, and
  for one that was built from other files.
- Jarvis Web makes a new site when you ask for a private one in the same words. It said that you had not asked for a site.
- A request in coding mode, or one from a coding app, is told at once that the model server was turned off, and what
  starts it again. Before, only a request in normal mode was.
- An answer that holds a rare line separator (U+2028, U+2029 or U+0085) arrives whole.
- A request whose connection drops right after the model's engine refused a token bias is tried again.
- `jarvisctl plugins review` shows a plugin repository that waits when none was downloaded before. It said that Git was
  not installed.
- Plugins: every file is checked out as it is in the repository, so the skill text that is read is the one `jarvisctl
  plugins review` shows. A repository with file names that are no text, or with folders nested without end, no longer
  ends an update of the others. `jarvisctl plugins install` puts back a marketplace that an update lost half-way.
- `jarvisctl plugins review` shows each line end and invisible letter inside a line as `?`, and takes a change as whole
  only when all of it was read. Plugins: Git gets no saved login and no settings of the user, also when the data folder
  lies in a repository. A repository with more than 100,000 files and folders is refused before any is written. Git may
  take 2 GB of memory, and it ends when Jarvis does.
- Jarvis Web can show or look at a picture again that a search listed earlier in the chat. The next message had
  forgotten it.
- T3 Code shows an announcement of more than 500 characters also when it is cut at a space. Jarvis had refused such a
  message of its own as a forgery.
- In T3 Code, a `/clear` that waits for a stopped request is always answered, and at most three prompts wait, `/clear`
  among them.
- Only files that Jarvis itself left half written are swept from the folder of T3 Code's sessions, never a link or a folder.
- When a site sends a download in Jarvis Web on to an address that cannot be read, Jarvis says that the download failed.
- A site that holds a report or plan of Jarvis no longer carries what the report was made from in a hidden comment.
- Keys of GitLab, Hugging Face, npm, Google and Stripe are masked wherever Jarvis hides secrets.
- A watch on a program that cannot be checked any more names the program instead of the screen.
- A watch on a program ends when three looks in a row fail, not after any three. The same goes for a watch for a freeze
  while its window is out of sight.
- When a file with your notes or with how Jarvis talks cannot be read for a moment, a change of it keeps what is in it.
- Jarvis Web keeps the links that a search listed, also after Jarvis was refused another page in between.
- In Jarvis Web, a request goes on after a restart also when you had just added words to it.
- In Jarvis Web, a message whose reply is still being written keeps the time you sent it when you reload the page.
- A sum that divides by a number too small to count, such as `pi / 1e-400`, says so. It gave no reason.
- A logarithm beside a very small, very large or nearly equal number is right (`log(pi, 1/10**400)`), the last digit of
  an answer is rounded once, and `965.% - 3` takes the percentage. Long sums of large fractions take a moment.
- Changes to one file come one after the other, whether a tool, the terminal client or the web page makes them: the
  second looks again and says that the file changed. When a folder stays in use, Jarvis Web says to wait for the other
  change. A folder that is deleted whole takes nothing with it that was moved out of it meanwhile, and is deleted to
  the end when others delete files in it. A folder of artifacts that Jarvis may not read is no longer called empty,
  and two first artifacts can be saved at the same time.
- A report that the terminal client reads counts for the hour's downloads only when it is sent.
- A plugin marketplace whose file nests too deep is left out, as any other file that cannot be read, and
  `jarvisctl doctor` can name a plugin's folder whose name is not text.
- Jarvis cannot stop the service of Jarvis Web on this PC any more, as it could not stop its voice service, its model
  server and its speech models before.
- When the saved reminders cannot be read, Jarvis says so and what to do. It said that there were none.
- A scheduled request runs once, even when it is given out twice or the clock is set back meanwhile. When Jarvis cannot
  tell whether a reminder or a request was done, it says so once, also after a crash or a power cut.
- A reminder that waits for your dictation or meeting to end is no longer lost when Jarvis restarts meanwhile, nor is one
  that comes at the same time as others when Jarvis is stopped or paused. Of a scheduled request that a pause cuts off,
  Jarvis says after the pause that it may not have been done.
- A reminder that is more than six hours late is said once to be perhaps missed. When the saved reminders were damaged,
  Jarvis says once that they are lost, and keeps a copy of the file.
- Reminders come again as soon as you have made their file private, as Jarvis asks. A restart was needed.
- Repeating reminders and requests come again at once after the PC's clock was ahead and is set right. A clock that is
  wrong for a moment brings none back and loses none.
- When the PC was off or asleep for several times of a repeating reminder or request, the latest of them counts.
- The first request in Jarvis Web after a start no longer reads every file of Jarvis's Python packages to find the
  compiled ones. On a busy disk that took more than half a minute.
- A computer that is signed out while Jarvis still listens, opens its speech models or speaks for it gets nothing of
  that any more: no words, no wake word and no sound. A speech model that hangs no longer holds the terminal client's
  connection and the account's place without end: each answer has a limit, and the work stops when the client leaves.
  A recording that nobody waits for any more is not transcribed, so others get their words sooner.
- An account can have one spoken reply on its way to the terminal client at a time. It is sent in pieces, within two
  minutes, so replies that nobody reads no longer fill the server's memory.
- A Spotify sign-in from Jarvis Web or the terminal client is saved only while its account may use Jarvis, is not
  paused and did not disconnect Spotify meanwhile.
- Jarvis Web can change and delete your Markdown and code artifacts again. On the Rust engine it was always told to
  read the file first, even when it had.
- In the chats on this PC, notes and code can be saved as an artifact again when they are longer than 200 characters.
- Jarvis Web replaces a file only with its whole new text. A save that says it holds a part of one is refused at any
  size, and a save whose encoding is not known says so.
- `jarvisctl update --apply` starts again only what ran before it, also when the update is undone. A model server that
  was off stays off, and a newer Strata waits until it runs, because Strata's test loads the model.
- A model server or a voice service that ran before an update and does not come back is tried again. When it still
  does not come back, the update names it and ends with exit code 1, also when there was nothing new for Jarvis. A
  model server that cannot start, or a speech process that cannot restart, does not keep the voice service down.
- A model server that you stop while `jarvisctl update --apply` runs stays off. One that failed is started again.
- `jarvisctl update --apply` names the model server or the voice service that it could not bring back also when another
  Jarvis command holds it up.
- An update that is told to end (`systemctl --user stop jarvis-update.service`) brings back what it had stopped, as it
  does after Ctrl+C, also when it was undoing itself already. The timer's job now has 30 minutes for that. With automatic
  updates on, the job you have is renewed by the first update after this one.
- `jarvisctl update` says that a newer Strata waits while the model server is off, and `jarvisctl doctor` gives a
  command that leaves the model server alone when the speech process does not answer.
- A changed setting leaves a model server that is off alone: `jarvisctl tools`, `pc-audio`, `wake`, `language` and
  `profile`, and a setting changed in the chat, restart only the voice service. The voice service itself starts no model
  server that nobody has started since login.
- Asked something while the model server is off, Jarvis says at once that it is off and how to turn it on. Users of
  Jarvis Web and of the terminal client on another computer keep reading that Jarvis cannot answer now.
- A computer that cancels a call while it waits in line can make its next call at once. It could read that another call
  was still running.
- Jarvis Web gives back the memory of a large call once it is answered. `jarvis-web` could hold 45 to 95 MB more for as
  long as it ran.
- `jarvisctl update` goes back when a program that the settings name does not fit the new version: the engine of
  `[webchat] engine_program`, or the program of `[tools] program`, without which no spoken request is answered.
- With the Rust engine, look-ups that begin together are all decided and logged before the first one runs, for the voice
  service and for Jarvis Web. The engine now says with each call how many follow, so it and Jarvis have to be of the
  same version: `jarvisctl update` builds both.
- In Jarvis Web, Jarvis can change and delete an artifact from an earlier request once it has read all of it. The
  Rust engine never told its tools which files it had read, so they always asked for another read.
- The Rust engine reads a file again after somebody else changed it, and after a restart in the middle of a request.
  It took the second read for a repeated one, so Jarvis could not change the file.
- A window is no longer closed, and nothing is opened or changed, by `jarvis-tools` for a request that you had stopped just
  before.
- A call that `jarvis-tools` cannot read ends by itself: Python does it, and the other calls the program has go on.
- After Jarvis has read a page, a web search can no longer carry some private addresses that went through before: a
  Tailscale address, an IPv4 address at the end of a sentence ("open 10.0.0.1."), some IPv6 addresses, and one that a
  word or a colon touches ("ip:fe80::1"). A question about `::` in C++ is no longer refused.
- A request that Jarvis hears in PC audio can no longer have it search for your name, birthday or other private details.
- The weather and the time in a place are not looked up when the "place" is a password, a key or a card number, or
  after Jarvis has read a page also an e-mail address, a phone number or a private address.
- A video download or a shell command that is stopped in its first moments no longer goes on unseen, in Python as well.
  When a stopped command was not seen to end, Jarvis says that something of it may still be running.
- A command in the background that you stop while it starts ends at once, and is never said to run. When it was not seen
  to end, Jarvis says that something of it may still be running.
- A server that `run_command` keeps in the background runs until it is stopped, its time is over or Jarvis ends, from
  whichever window you asked for it.
- When Jarvis is killed, the command it runs ends with it, and a `run_command` begins only once that is sure. What a
  `pc_shell` command had started may go on until its time limit.
- A Spotify command can no longer take effect minutes after Jarvis said that it may have run, when the program that sends
  it had been frozen.
- An update that replaces a damaged build of the Rust programs swaps the two in one step, so one that is killed never
  leaves Jarvis without programs.
- `jarvisctl update --apply` notices when one of Jarvis's Rust programs was damaged on the drive and gets it again, also
  without a newer version. Such a program was taken for whole as long as it could still start.
- `jarvisctl update --apply` leaves a link that you made among Strata's old versions alone and goes on. It stopped there,
  so other old versions stayed.
- `jarvisctl setup` and `uninstall` know the `jarvisctl` link in `~/.local/bin` when the checkout is reached through a
  linked folder. They took it for somebody else's.
- `jarvisctl setup` saves a relative path you give it, such as `--data-dir models`, as the full path. It was saved as
  written and meant another folder wherever Jarvis ran.
- `jarvisctl update --apply` said that Strata was not updated when it was, and only its old versions could not be
  removed. It now says both.
- An update that is undone gives the model server's profile back with the rights it had, for you alone.
- `jarvisctl uninstall` no longer deletes files of yours in Jarvis's Python environment (`.venv`), such as a model, a
  voice or a script you put there. With one of them in it the whole environment stays, and a note names the file. What
  you put there, or in place of the `jarvisctl` link, while the command waits for your `yes` stays, too.
- A service of your own that has the name of one of Jarvis's, such as `jarvis.service`, stays as it is. `jarvisctl setup`
  and `jarvisctl update --auto` name its file and change nothing until you move it away, and `jarvisctl uninstall`
  without an install record leaves it alone.
- `jarvisctl setup`, stopped while it asks for the key of another computer's model server, leaves a terminal that shows
  what you type. After a signal such as a closed session, or Ctrl+Z, the terminal hid it for good.
- `jarvisctl setup` and `restart` give up after two minutes, and say so, when another Jarvis command changes the mode and
  does not finish. They waited without an end.
- `jarvisctl setup` refuses a Strata run config with values only Python reads (`NaN`, half a letter, very deep lists),
  and says what is wrong in a sentence when its own files cannot be written. It stopped with a Python traceback.
- Words you say over the notice that Jarvis can't work on requests, or that it lost track of one, are now a request of
  their own. While no engine started, the voice began the old request again without end; after a crash it could do
  twice what it had done already.
- A request that was heard in PC audio and that you took over stays yours when it changes to coding mode. Jarvis
  refused what you asked for in it, and the Rust engine lost what the other person had added before.
- What the Rust engine sums up of a long request heard in PC audio no longer enters your own conversation.
- A screenshot of a web page that has moved on to another site is named after the site it shows, not the one that was
  opened.
- Jarvis Web goes on with its own context window when the model server names one it cannot have. On the Rust engine
  every request ended.
- The Rust engine no longer loads the first part of a guide a second time when the model asks for it by number.
- What you ruled out in a request to Jarvis Web ("change nothing", "run no commands") stays ruled out when you add
  words.
- A site in Jarvis Web is handed over although Jarvis also tried to save a separate artifact you had not asked for.
  That artifact is refused, and on the Rust engine the refusal counted as unfinished work.
- A request that the model server turns down ends at once. On the Rust engine it was sent again for over two minutes.
- A long request in which you write `<heard>` yourself keeps your words as yours when the Rust engine sums it up.
  That now also holds for a request that was heard in PC audio and that you took over.
- Jarvis Web is told again when to read its guides to designing a page, writing code and handling secrets. The Rust
  engine had them, but its instructions no longer named them.
- A new chat in Jarvis Web whose first message you interrupt is no longer reported as missing for a moment, which
  could send the page back to the start.
- A name in `files.deny` now also shuts a file whose name stores an accent apart from its letter, as some systems do.
- Jarvis Web's instructions no longer name `browser_preview` when you have switched it off.
- A signed-in computer can no longer get an answer almost for free, with the model's real name in it, by asking for a
  stream in a way the server did not count as one. Each field of a model call must now be of its own type. A call that
  the model server never answers counts against the account's limits, too. A line of a streamed answer that the
  server does not know goes no further, because it could name the model.
- Accounts that keep large uploads waiting can no longer keep the owner's out. An upload that stops short of its end is
  given up after 15 seconds.
- The download and voice tools never replace or delete a model or voice that is not Jarvis's own. `tools/get_singer.py` and
  `tools/get_speech_tools.py` name a file that is in the way and stop, and `tools/voice_clone.py build` stops when a
  voice has that name. Before, they wrote over it, and `get_singer.py` deleted whatever else was in the singer's folder.
- `jarvisctl update --apply` keeps an old Strata version with a model of yours in it, also when no run config names the
  model.
- What you add while Jarvis works is no longer told to it twice in your next message, in the terminal client and in
  Jarvis Web.
- The terminal client no longer loses its connection when it asks for the next step at the moment one is done. The
  server took that request for a broken message.
- Jarvis Web shows nothing that a removed account shared: its public documents and sites answer like links that do not
  exist. They are back when the account is approved again.
- A shared document can no longer fill the memory of the web server (a small table with many columns and empty rows) or
  keep it busy for minutes (a long run of `[`). Whoever had the link could cause it.
- A request in Jarvis Web no longer hangs when the model writes half of an emoji. A � stands in its place.
- When a request in Jarvis Web fails after it began to run a command or a tool, the chat keeps it. The next request
  knows what may already have been done, and the audit log says that the outcome is unknown.
- A long chat in Jarvis Web no longer loses its oldest messages without a word. They are summarized as soon as the
  chat has no room for them, and when that fails, Jarvis keeps short excerpts and the reply says that the chat was trimmed.
  In the `jarvis` client, too, excerpts stand in for what no longer fits.
- In the `jarvis` client a request begins with what the model server counted before in the same chat. A chat that still fits
  is no longer cut or summarized because its size was guessed too high.
- When the oldest exchanges of a long conversation cannot be summarized, Jarvis forgets several at once and not one after
  each reply. The model server then reads the whole conversation again only once in many requests.
- When the Rust engine's program goes missing or no longer fits while Jarvis Web runs, a request gets the maintenance
  message. The engine answers again once its program is back.
- When Jarvis Web forgot some of the memories you chose and then failed on one, the audit log named none of them. It
  now names those that are gone, and says so when one got no answer (`memory_forget_unknown`).
- The audit log of Jarvis Web takes only the Rust engine's own decisions from it, not any event the engine names.
- A Word or Excel file with tags nested thousands deep no longer ends the terminal client; it is refused like any other
  damaged file.
- Reloading Jarvis Web during the first reply of a new chat comes back to that reply. The chat had no address
  until the reply had ended, so the page opened empty.
- **Sign out** on a shared artifact works in a browser. It was answered with an error, and the visitor stayed signed in.
- An artifact shared with someone's Google address opens for them when they are signed in to Jarvis Web with it. They
  were asked to sign in again.
- `jarvisctl update --apply` removes an old Strata engine again when another kind of engine has a folder of the same
  name. An engine made for one kind of model is kept while the model's run config names a file in it.
- Jarvis no longer says that a window was not moved, changed or closed when the desktop was only slow to answer. It
  looks at the window and says what it sees.
- Jarvis no longer says that a program or page was not opened when the desktop was only slow to answer, which could
  open it twice. It waits longer for that answer now, and then says that it does not know.
- Jarvis no longer opens a program or page, changes or closes a window, or changes the volume, a media player or the
  PC's power for a request that was stopped just before.
- Jarvis no longer says that the volume was not changed when the sound server was only slow to answer, but that it does
  not know.
- Moving a fullscreen window stops when a game becomes fullscreen meanwhile where the window is or goes. Such a game
  could crash. It also stops when the window closes on the way, where the next window could be moved instead.
- Jarvis moves no window to the background while the background is shown over a fullscreen game, and makes none there
  fullscreen or floating.
- When you open a second window of a program that Jarvis is just opening, yours is no longer moved along.
  Jarvis now knows which window came from its own start.
- A program is stopped from PC audio only while all its windows were opened from there.
- "Pause everything" stops when you cancel it, and Jarvis names the players that it paused when another one refuses.
- When a fullscreen window closes while it is moved, Jarvis says that another window may have been changed instead. It
  said that none was.
- A change of a window that you named by its program is not made to another window that got its place in Hyprland's list
  meanwhile.
- A fullscreen window that is told to leave fullscreen and does not show it yet is no longer said to have stayed as it
  was: Jarvis says that it is uncertain.
- Jarvis no longer says that a page was opened when it could not tell which workspace is on screen and opened nothing.
- Jarvis sees a fullscreen game on a workspace you gave a name of its own. Since Hyprland 0.57 it was missed there, so a
  window could be opened or moved beside it. The window list no longer takes a workspace that you named `background` for
  Jarvis's own background.
- Jarvis no longer runs a linter again in the terminal client when it has just read the linter's result.
- Text with hundreds of blank lines no longer holds Jarvis up while its secrets are masked. 1,500 lines took 14 seconds,
  and the time grew with the cube of their number.
- `jarvisctl update --apply` no longer reports that the voice service is not answering when it is, and no longer takes a
  good update back for it. Its last check looked in the terminal client's folder instead of the server's.
- A message you interrupt in Jarvis Web with another one before Jarvis wrote anything stays in the chat, marked as
  stopped. It vanished before. A reply that was whole just as you stopped it is kept too.
- Jarvis Web answers again when Spotify's operations run in Rust, which is the default. Every message ended in the
  words about maintenance.
- When Jarvis is asked to send a whole-file change again to confirm it, the second try goes through instead of being
  refused as a repeat.
- When the model stops answering after Jarvis already did something, Jarvis Web says what was done and that it is
  under maintenance. Before, it gave the desktop's words about the model.
- Jarvis takes two more kinds of shell command as serious: one that Python starts with `-m` and no space after it, as in
  `python -mpdm run sudo reboot`, and one of Jarvis's own that `xargs` starts. A command with many `env` in a row or
  deep nesting no longer takes long to judge or fails: Jarvis takes it as serious. A warning or `-X` option before the
  `-m` no longer hides it, as in `python -Wm -m uv run sudo reboot`. A few lines are no longer taken as serious, because
  they start nothing of the kind: `python -mfoomuv run sudo reboot`, `python -W -m uv run sudo reboot`, and lines whose
  digits are not ASCII, such as `٣>x reboot` and `python٣ -c x`.
- Jarvis also takes its own command as serious when a shell or Python's `-m` starts it, as in
  `sh .venv/bin/jarvisctl forget` and `python -m jarvis_host.cli forget`, and code that joined options hide, as in
  `python -Pc '…'` and `perl -we '…'`. `python -c '…' -m uv run ls` is serious for its code.
  It reads the options of each interpreter and shell as that program does, so `ruby -W0e '…'` and
  `bash -ceuo pipefail 'sudo reboot'` are serious, and `python -I a.py` and `node --test` no longer are. So is code in a
  `data:` address, as in `node --import='data:…'`, and `uv run` with Jarvis's own file.
- A search also refuses some regular expressions that could take forever when a space or a comment hides the repeat, as in
  `(a+)(?#again)+`, or when the repeat is written `{,}`. What only stands in a comment no longer gets one refused.
- Jarvis says what is wrong when you change a file by a path through another file or an endless link, and lists a folder
  that holds a link to itself. Before, both ended in an error without a reason.
- Words you say over an answer that Jarvis gave on the last step of a request, or after its time ran out, are answered.
  Before, that request never ended.
- Jarvis Web always says that a file is too large when it is. Before, it could report another error, depending on timing.
- A page that opens more connections than Jarvis's web proxy takes at once is always told so. On a busy computer the
  answer could be lost.
- Jarvis Web no longer tells you to check your connection when the service is down. It says that Jarvis is under
  maintenance, and that you are offline only when your device is.
- When the web server restarts during a request, Jarvis no longer says that nothing was done after a command or
  edit had already gone through.
- Several searches of a project that find nothing no longer make Jarvis stop looking, as long as each looks
  for something else.
- When Spotify limits an account connected to your server, that account's later requests are refused until the limit
  ends, without asking Spotify. Before, each one asked again. An error in Spotify's own words is now marked as such.
- Jarvis Web over direct HTTPS knows who is signed in when a browser sends its cookies one by one, as browsers
  may over HTTP/3.
- An account can no longer pass its limit of 20 computers by allowing many codes before the computers use them.
- Over direct HTTPS, a gateway call sent with HTTP/2 or HTTP/3 that waited for the model was given up after a
  second. It now waits its turn, and ends when the client cancels it.
- An allowed sign-in code signs in one computer. Requests sent at the same moment with one code each
  signed in a computer.
- A week's forecast for which the weather service has no days now says so, instead of failing without a reason.
- A new conversation starts without the cookies that sites set in the one before.
- A page that sends Jarvis on to a broken address (`//[`) is reported as unreadable, instead of failing without a
  reason.
- A page with a broken picture address in it can be read.
- Pages can no longer be read from two more address ranges that are never public sites: `5f00::/16` and
  `100:0:0:1::/64`.
- A very long answer in the CLI goes on up to 12 times instead of three, without repeating the words around
  each cut. What was already written stays when the rest cannot be fetched. An answer that repeats itself stops.
- When an action worked but Jarvis found no words for it, the CLI says "Done." instead of showing an error.
- A request from an editor that uses up its steps or tool calls ends with an answer from what was found
  instead of an error, also when you added words during the last answer.
- Jarvis no longer sends you to the chat window, which is gone: PC audio is turned on in its settings
  (`jarvisctl pc-audio on`, or the panel in the bar), and changed plugins are used after `jarvisctl restart`.
- The host's messages and docs name its own command, `jarvisctl`, where they said `jarvis`, and installs and
  updates follow `dev` unless `update.branch` names another branch. An install that chose `main` before has to
  name it again (`jarvisctl setup --update-branch main`), because a value equal to the default was not saved.
- The host no longer keeps recordings of what you dictate in the CLI. It kept up to 16 of them.
- An unsent recording in Web was deleted after a day only if you dictated again. Now it always is.
- In long CLI work, Jarvis's own earlier thinking filled the context window and the work was summarized every few
  steps. The thinking now goes first, and calls and results stay whole. Notes that run a little long are kept, too.
- The CLI no longer tries to lint its change when you asked it not to run commands.
- A CLI page preview that closed after a pause can be opened again. That was refused as a repeat.
- If you sign out or withdraw the folder's trust while the CLI asks to open a page preview, a yes no longer opens it.
  The CLI then no longer names the chat or repeats a lost model call either.
- Words you add while the CLI works are no longer lost when they arrive just after an empty or rejected reply.
- The CLI can run the same test again after it fixes a file. Before, the second run was refused as a repeat.
- A CLI answer that reaches the length limit keeps its text and says so, and a file too long for one answer is
  written in parts. Both used to end the request with an error.
- On a phone, the new site form no longer leaves a tall gap under each label, and the example text in its
  fields is easier to read.
- Web's home page on a wide screen shows **Continue a chat** and **Quick access** under the message box again.
- Jarvis told people on Web and in the CLI which model answers them, and the CLI showed it in its status line. It now
  shares only what Diagnostics shows. The terms of use now mention that Jarvis keeps the name and system of each browser
  you sign in with, so everyone is asked to accept them again.
- Hands-free listening on Web and in the CLI checked the last bit of a finished spoken request for the wake word. That
  audio is now dropped.
- The CLI never sent pictures to the model, not even the screenshots Jarvis takes to check a page it built. The server
  did not say that its model can see, and the CLI took that as no.
- The CLI's page preview opens a project folder as it is and leaves out hidden files and packages. Jarvis had to make a
  copy first. A refusal of its own no longer counts as untrusted text, which blocked the next try.
- A task list that the CLI sends again unchanged no longer shows as blocked.
- Linting took most of the time when the CLI built something new, up to 17 minutes for a small game. Jarvis now lets the
  tools fix what they can, corrects the rest in one step, and does not apply TypeScript's type rules to plain JavaScript.
- The CLI could replace a whole file with its first few lines. A replacement that drops more than half of a longer
  file is now questioned once.
- A failed edit in the CLI says whether the text was missing or found several times, and where it may be now. A folder
  that cannot be served names the file in the way.
- The CLI's model reads the start and end of a command's output over 12,000 characters. The rest stays in a file. One
  command could fill a fifth of its context.
- In the CLI, Up recalls earlier input while Jarvis works. Messages sent during the work are saved to that
  history, and the same input twice in a row counts once.
- In the CLI, Up takes waiting messages out of the queue and into the message box, where you can edit, resend
  or clear them. It replaces the separate edit mode, which could not drop a queued command.
- Stopping a CLI request before anything came of it puts it back into the message box and takes it out of the
  conversation. A request that already did something stays, marked as interrupted.
- A CLI compaction could replace long work with a stray thought in place of notes. Jarvis then forgot a bug it
  had just found and described files that did not exist. Notes now need their headings, name every file
  written, and are no longer shown to the model as its own words.
- The CLI starts a new project the same way each time: in the open folder when that is empty, otherwise in a new
  folder of its own. It now checks the folder instead of leaving that to the model,
  and brings up the setup and testing guides, which it sometimes skipped.
- `/compact` followed by an instruction, such as what alone to keep, is now obeyed.
- A page check in the CLI preview lists at most 12 controls of one kind in a row. A game board with 200 cells took
  a twelfth of the context window at every key press.
- The CLI refused its own game guide.
- The CLI looks up named people, companies, products and works before it answers. It gave wrong names from memory.
  Asked to check an answer, it compares each name, date and figure with the pages.
- The CLI no longer ends a request when the connection to Jarvis drops, for example while the server restarts. It
  asks for the same step again, up to ten times with growing pauses, and keeps the finished work. The progress line
  shows the reason, the seconds left and the try. A busy server is asked again too.
- The CLI notices within about a minute that the network went away while Jarvis was thinking. It could take ten.
- When the server refuses a change to a Web file or site, the CLI shows the reason instead of only an HTTP number.
- Jarvis could make up the time or the weather in a longer chat, in the CLI, on Web and by voice. Earlier replies
  now come back with the thinking behind them, since without it the model stopped thinking and looking things up. A
  time or temperature given without a look-up is dropped, and the model has to call a tool first.
- An empty reply from the model no longer ends a CLI request. It is asked again, up to twice.
- The dot before a CLI reply has the colour of the text, as in Claude Code.
- After `/compact`, Web kept reminding Jarvis of the task list saved at that point, even once those tasks were done.
- Sources in CLI answers show the site's name as a link, once for a list that shares it. Some answers showed the
  internal markup around a source.
- Lists and errors in the CLI look as in Claude Code: a plain `-`, and an error in red with the same marker as a
  reply. An empty folder is called that, not one path.
- Token counts in the CLI no longer start with `~`.
- CLI answers to simple questions are one short sentence, without background or closing offers.
- The CLI's weather no longer gives a low chance of rain beside a forecast of rain.
- The CLI's question about trusting a folder starts at the top of the window, as in Claude Code. It sat at the
  bottom of an empty one.
- Files the CLI writes end with a line break. The last one was lost in every file.
- The CLI no longer saves a note for every folder when you asked for this session only.
- CLI edits show the lines that really changed, on a backdrop like Claude Code's. A small edit was shown as
  the whole block removed and added again.
- **Jump to bottom** no longer moves the task list, and has the same backdrop as your messages.
- CLI answers stop at what was asked, a code block is followed by a blank line, ticked items use a symbol that
  common fonts have, and the progress symbol moves at Claude Code's pace.
- A finished task list stays in the CLI conversation above the answer. The finish line shows whole seconds
  and a rounded TPS. Commands no longer show the step into the project folder.
- **Jump to bottom** in the CLI is a button with its own backdrop and counts new messages. The Linux text
  console and the old Windows console window get symbols their fonts have.
- A CLI file change or update could be refused with a wrong reason when a program started at the same moment.
- The CLI answers the earlier question as well when a message adds to it, and opens a page before it calls a
  figure current.
- The CLI summarized long work at about 71% of the context window. It now waits for the share set in
  `chat.auto_compact_percent`, 80% by default.
- After a rebuild, the CLI refused to open the browser preview again and kept looking at the old page.
- A CLI answer that named the served page with a slightly different address lost all its other words.
- The browser preview can press the arrow keys. The transcript says what each preview step did instead of
  showing internal identifiers.
- The CLI asks Jarvis to try out what it built, and sends files of up to 12,000 characters in one call.
- Inline code in CLI answers no longer has the colour of a warning, and Jarvis no longer names its internal
  tools to you.
- `/config`, `/status` and `/usage` no longer leave a line in the CLI conversation.
- The CLI no longer refuses its own next change to a file with "File or folder changed" after it
  rewrote the file or reread part of it. In automatic modes it can replace a file it has read in one
  call. A change by anyone else still stops it.
- The CLI no longer says it saved something when it called no tool. It makes the call first, or says
  it was not done. A recap may still name what earlier requests did.
- CLI answers name the page or file they rely on instead of showing labels such as `[S1]`.
- The CLI stops rereading a web page that gave the same text before.
- The CLI reminder about an outdated task list never reached Jarvis during a long request. It now
  comes after two steps of work, as a message of its own.
- In the CLI, a waiting message looks like a message and sits apart from the task list. The conversation
  keeps a blank line below the header at every scroll position. Every compaction shows the same notice.
- A CLI command that started a server in the background kept Jarvis waiting until it ran out of time.
  On Linux and macOS the command now returns when it is over, and the server runs until the chat closes.
- A command that ran out of time ended the whole request. Jarvis now hears about it and carries on.
- The CLI did not tell Jarvis which folder it works in, so it could invent one such as `/workspace`. It
  now starts in the open folder, uses relative paths, and a wrong guess is explained.
- `serve_site` and the browser preview refused the full path of a folder in the project with an unrelated
  message. A refused folder now says what to choose instead.
- CLI answers showed the `#` marks of headings and lost the blank line after a list.
- After `/compact` failed once, for example because the server was busy, the CLI refused to try again.
- The CLI context figure no longer jumps when a task ends. It now uses the model server's own count.
- The CLI shows Jarvis's own answer when it cannot confirm every claim, with a short note. Before, a
  finished job could end with only “I could only confirm that the page loaded.” Passing tests, builds
  and browser checks now count as support for saying so.
- The CLI accepts a long file section instead of refusing it, and a refused call says which argument was
  wrong. Such calls show as failed, not blocked. A file written in parts no longer joins two parts on
  one line.
- When the CLI picks a PDF, Word or Excel tool for a text file, it is told which tool to use. Before,
  that mistake also blocked every other edit in the request.
- The CLI menu, progress line and transcript no longer touch each other. YOLO and YOLOFR no longer open
  with a warning, because the footer shows the mode.
- After summarizing a long task, the CLI cut every later file or page it read to about 1,800
  characters. New results now reach the model whole, and only older ones are shortened when space
  runs out.
- A CLI request in a long conversation no longer summarizes after every read and then fails with
  “Try a smaller file”. The older conversation makes room instead.
- Summaries of long tasks in Web, voice and the CLI keep the goal you gave, even when the request
  was a short reply to a question. They also read more of each result.
- Jarvis can read a file or page again once after a summary replaced the first result. It never
  repeats an action.
- Jarvis remembers what a stopped request did, in Web and the CLI, and the CLI also keeps one that
  failed partway. Text from outside stays marked as such.
- An unfinished task list from an earlier request no longer appears as the current work.
- A full Web chat is summarized with what its tools returned. Before, those results were dropped after a
  reply and the summary never saw them.
- `/compact` and automatic summaries also cover one long exchange, in Web and the CLI, instead of
  answering that there is nothing to compact.
- Summaries say what you asked for, what is open, where the work stopped and what comes next, and can
  be longer. Jarvis no longer accepts a summary of a few words, such as “Updated.”
- After you stop a request in Web, Jarvis still has what its tools returned, and no longer guesses it.
- In Web, an answer to Jarvis’s question lets it do what your request asked for. Before, a short answer
  left the workspace read-only.
- The CLI reports a failed summary and tries again, and shows when it summarizes.
- Web pickers and setting proposals stay in place after you answer. Your answer is sent on its own,
  and a choice that starts with `/` or `!` never runs as a command.
- **Download all** in Web's Files takes up to 100,000 files and 10 GB. It used to stop at 50 MB or 1,000 files. The ZIP is
  written as it downloads, within your hourly download limit. A file with a Hebrew or other non-Latin name downloads too.
- Large downloads finish over the web gateway's own HTTPS listener. HTTP/2 used to drop them, and one cut short could
  look complete.
- Reloading a page in Web shows that page's outline while it loads. Every page used to start as a chat and then change.
- Menus and the context panel in Web open in place, without a jump on the first frame.
- After you interrupt Jarvis, your next request no longer waits for the voice to finish a sentence that was dropped.
- Web's file editor keeps Ctrl+Z after Enter and stays quick in long files. Delete and forget
  confirmations keep keyboard focus. Account-linking errors show in full at the top of **Account**.
- Web's buttons are finger-sized on touch screens, and a page that fails to load offers **Try again**.
- Updating a hosted site or restoring its previous version keeps the time it stays online. Both used to set it
  to 12 hours, which cut a longer one short.
- A chat that fails to load in Web stays open with what was already shown, in place of an empty new chat, and
  loads when the connection returns. A chat you come back to opens where you were reading, if it has no new messages.
- Escape in Web closes only the topmost window, and Back on Android, in browsers that support it, closes a window or
  the sidebar before it leaves the page. Leaving the page with an unsaved personality asks first.
- A todo list you fold in Web stays folded in its own chat only, and one Jarvis clears no longer brings an older list
  back.
- Web shows Hebrew and Arabic in the right order: a number stays with its unit (`35 °C`, `5.8 kW`), a file name keeps
  its ending, a question mark its side, and a long title loses its end and not its beginning. Times read naturally
  in Hebrew (`דקה ושנייה`). Checkboxes in a reply are small again on a phone.
- Web's copy buttons say when a copy fails. A used-up limit says "Limit reached", and the
  terms link on the sign-in and terms pages is underlined.

- Fixed a gateway disconnect before the first reply when the gateway and
  Strata run on the same machine.

- Fixed a crash on the first secure WebSocket connection in CLI build b2253.
  Chat could stop with “Stream reader stopped” before sending the first prompt.
  Voice connections used the same affected setup.

- Jarvis Web fallback reply playback now uses the finished request ID and reply text
  directly instead of reading them from the animating message list, fixing missing-reply
  lookups and audio cache misses.
- The CLI declines overlapping and repeated compactions. An incomplete summary
  leaves the conversation intact. Long requests can make room for more work,
  and a notice during a streamed reply keeps the text already shown.
- Jarvis Web reconnects to the same request even after the reply is saved.
  Restarted runs keep their pictures and earlier steps. Playing a saved reply
  still selects it after the oldest exchange leaves a long chat.
- The CLI can summarize multilingual history in small context windows.
  Web labels trims separately and restores saved text when a stopped reply
  reconnects before the next queued request.
- Web keeps excerpts when it cannot summarize earlier exchanges. The context
  meter marks estimates after compaction and reload. Compressing a transcript
  no longer overwrites an exchange arriving at the same time.

- Rust CLI releases now use the full commit count at publication for the build number shown by
  `jarvis --version` and checked by `jarvis update`.

- `jarvis update` now checks for and installs newer Jarvis Web builds.
  Terminal help and diagnostics wrap to fit the window. Unlimited usage
  shows the amount without an empty meter.

- The native terminal keeps the line below the banner when settings open.
  Footer readings sit closer together. Usage aligns amounts with percentages
  and separates unlimited token and transfer totals.

- The Web message box has **+** on the left and effort, **Dictate** and **Start voice**
  on the right. Enter sends the message. Shift+Enter adds a line.
- Jarvis Web keeps drafts separate by chat, preserves edits when switching views and
  ignores late file and memory results. Back and Forward now restore workspace views.
- Phone layouts keep history, file actions and site forms reachable. Form fields and
  placeholders use the current theme’s text colors. Charts, diagrams and file previews support keyboard navigation.
- You can review who will see an artifact before publishing. Deleting an artifact warns
  that its share link will stop working. Usage and Devices let you retry failed requests.
  Shared Markdown now displays numbered lists and tables.

- The native Windows test archive links the Visual C++ runtime statically so a clean
  machine can start it without installing the redistributable.

- The Python CLI can retry interrupted actions. After cancellation, Jarvis
  checks what changed and follows your latest request.
- Terminal and one-shot requests no longer stop at a fixed time, step or tool
  count. The CLI shows the release commit count as its build number.
- A terminal turn can finish while its final redraw is being scheduled. The worker now
  drops that redraw if the terminal event loop has already shut down.

- In terminal chat, `/clear` now restores the welcome screen and resets context usage.
  Prompts and replies have space between them, and `/effort` confirms the selection once.

- Web chat initializes a new conversation database once when the first reply and readers
  arrive together. This prevents a database lock from losing that reply.

- The tester package starts without the owner package and keeps separate local data. Archive includes
  the saved conversation and refuses to replace an existing file.
- The tester CLI shows the gateway's reset times, sends the file revision on rename, and reports
  interrupted responses. Command and folder prompts display control characters visibly.
- Artifact links no longer expose replacement content. Direct workspace requests cannot read
  internal scratch folders.

- The Omarchy panel can enable PC audio while Jarvis runs. The microphone, speaker, and model stay
  running. The listening switch in chat settings and `jarvis pc-audio on` or `off` also apply live.
- Changing voice or speaking speed in the Omarchy panel or on the command line updates the speaker
  while Jarvis runs.

- Tapping the web chat's thinking-effort button on a phone while its panel is open closes the panel again. The
  button's second tap re-opened the panel the press had just dismissed, because a touchscreen reports the finger
  leaving the button before the tap's click, and the button took that as a press that would not click.

- The web chat no longer hears Jarvis's own reply as part of your request. A reply that became ready while you were
  talking was spoken over you, and Firefox's echo removal did not take it out of the microphone's sound. Jarvis is
  now silent while you talk to the page; a reply that was waiting is dropped if you said something, and spoken if
  you did not.

- A web chat reply is spoken while it is being written again, with **Speak replies** on or hands-free. The page
  mistook the pieces of speech for events it had already read, so it spoke only once the whole reply was done.

- Hands-free listening no longer stops with "Another tab is listening" at the first key press after a reload.

- Watching a video no longer stops the local model: its sound was always transcribed on the graphics card, also
  when the card was full, which pushed the model off it. It now keeps to the processor when there is no room, as
  spoken requests do.
- A spoken request no longer waits up to ten seconds to be made out while the graphics card is full.
  Whisper needs about 2 GB of the card for a moment; without that much free, the local model was moved
  off the card and back. Such a request is now transcribed on the CPU, in about a second and a half.

- Speech-to-text on the graphics card no longer hears a request twice ("What time is it? What time is
  it?") and gets more names right: Whisper uses its full window there. The window cut to the clip, which
  `audio.transcribe_short_window` sets, is now only for the CPU, where it is several times faster.

- "The maintenance is scheduled to end at eleven" is no longer taken for something Jarvis says it did and
  answered with "That was not done."

- A time with a zone in a search result or a page ("11 AM PST") now reaches the model on your own clock,
  with how long ago it was or how long is left. The model used to work the offset out itself and could say
  that something had ended when it had not.

- A fullscreen window counts as a game that could crash only when it may be one. A fullscreen editor or
  browser no longer keeps programs and pages from opening, or windows beside it from being changed. A
  window whose program is not known still counts as a game.

- Jarvis opens the game you name, not the Steam client, when speech-to-text ran the name together or
  misspelled it, and no longer says nothing after opening only Steam.

- Words you say over a request that has used up its look-ups can now be acted on. Before, Jarvis could only
  answer them.

- An action refused once can be made again after another action ran. It was taken for a repeat.

- Jarvis no longer says that a program is already open or running without looking, and tries what a
  misheard request most likely meant before asking what you meant.

- Jarvis takes a game out of fullscreen only when you ask for that, not to make room for something else.

- Asked to stop a program whose name was misheard, Jarvis sees which programs have a window open and can
  pick the one you meant.

- The web chat's queue is kept by the server, per chat, and sends itself when a reply ends, whoever
  is watching (ADR 0055). It lived in the open page: a message queued in a chat you then left, or
  in a tab you reloaded or closed, was never sent. Stop no longer pauses the queue: the next message
  starts, as in Claude Code. After an error the chat's queue waits for **Send now**. Steers a reply
  never read or refused go to the front of the queue.

- Stop in the web chat's "Jarvis is working in …" line works again: it named the chat alone, and
  the server refused every stop without a request ID ("Invalid request."), so the run went on.
  Stop and steer now name the run by its request or by its chat, from any tab or device.

- A web chat Stop pressed right after Send is no longer lost. Over a slow link it could reach the
  server before the message, find nothing running and let the message run to its end; the server
  now keeps such a stop for a minute and ends that message at once.

- A web chat's next request no longer writes into or deletes the run files of the one before it.
  Both runs used files named by the chat, so a queued message's run appended to the last run's
  events and lost its own files when that run's speech ended, which broke following it again and
  resuming it after a restart. Each run's files are now named by its request too.

- A stopped web chat request no longer vanishes. Your words, the steers it read, the reply as far as
  it was written and its steps are saved with the chat, marked stopped, and the next request knows
  you stopped it there. This deliberately changes the earlier rule that nothing of a stopped
  request is saved; a request stopped before it wrote or did anything still saves nothing.

- The web chat page shows the server's queue instead of keeping its own. Queued messages are
  still there after a reload, in another tab and on a phone, and when a reply ends the page follows
  the next one the server starts. After a failed reply the queue says `Paused: the last reply
  failed` with **Send now** on each message. A queued message whose reply failed is first in the
  queue again. A message you sent whose reply failed before it made anything comes back to the box.
  A command typed while a reply runs (`/new`, `/theme`) runs at once instead of waiting in the queue. A new chat that only holds queued messages, because Jarvis
  works in another chat, stays in the sidebar after a reload with the number waiting, and opens to
  its queue. While Jarvis works in another chat, the send button and the hint say **Queue**.

- A web chat reply that was stopped stays on the page with its steps, in its chat, marked
  **Stopped** under the reply, and still has the mark when the chat is opened again. A stop before
  the reply made anything still gives your words back to the box, and the line above the box says
  so. A Stop that starts the next queued message, in this chat or another, says that too. Stop from
  another tab or after a reload says `Nothing was running.` when the run had already ended.

- Esc stops a running reply in the web chat from anywhere on the page, not only from the message box.
  A dialog, a menu or another text field keeps its own Esc.

- The "Jarvis is working in …" line in the web chat counts every second for the first minute, and
  then every 15 seconds. It used to redraw every 15 seconds, so it showed `3 s` for a run 8 seconds
  old.

- On a phone, the message box shows **Queue** or **Steer** and **Stop** as words while a reply
  runs. **Queue** and **Steer** were icons alone there, and **Stop** became one once you typed.

- A steer typed in the web chat no longer throws away the answer being written. It cut off the
  answer, as a word spoken over a voice reply does, and the reply started over. This happened twice
  in a row in a live test. As in Claude Code, a typed steer now stops only what has not been shown
  (thinking, or a tool call being written); an answer already showing is finished and the words are
  sent next.

- A correct answer that tells what someone else did ("By the 1700s, the game had taken shape in
  England") is no longer replaced with "That was not done." The claim guard read "<thing> had taken"
  as Jarvis reporting a deed. A person ("he", "she", "who") or an auxiliary verb ("had") in the
  subject now marks the sentence as someone else's deed; "They are sent." still counts as Jarvis's.

- The web chat's spoken replies no longer arrive long after their text or take as long to play
  again. Speech went to the page as base64 WAV, about 115 KB a second with the BlueTTS voices,
  often more than one connection of the public link carried (90 to 130 KB/s measured): the audio
  fell behind and held back the reply's text in the same stream, and each **Play** fetched the
  whole recording again. A browser that plays Ogg Opus now gets the speech as Opus at 32 kbit/s
  (about a twentieth the size, encoded by FFmpeg); any other browser, or a server without FFmpeg,
  still gets WAV. The page keeps the last 12 replies it played for playing again.

- Closing a window or stopping a program on the owner's own request is no longer refused because an
  earlier turn of the conversation read a web page or Spotify's results: only outside text read in
  the request itself refuses them, as for every other action (ADR 0042, amended). That refusal now
  names what was read and tells the model asking again will do it, so it no longer guesses where
  the request came from.
- The web chat's Bash in coding mode is no longer refused because an earlier request of the chat
  read a web page or search results: a chat that read one page used to lose Bash until it was
  forgotten. Only outside text read in the request itself refuses a command now (ADR 0042, amended),
  and that refusal says asking again in a new message will run it.
- Asked whether something given in another time zone has started or ended ("7 to 11 AM PST"),
  Jarvis compared it with the local clock as if both were the same zone. `time_now` now tells the
  model which zone its clock is in and the time in UTC, and to convert the other time first.
- The web chat plays a spoken reply from its first sentence: audio Jarvis made before the page
  began reading its request's events was lost, since audio is never kept for later. The page that
  sends a request now follows it from before it starts.
- A web chat reply can watch its next video as soon as the last one's answer arrives. Asking before
  the finished watch's thread had ended was refused as a broken protocol.
- The web chat's **Whitelist** lists each person once: a Google email and a Discord ID linked to one
  profile, or sharing one verified email, were two rows (one per approval) and are now one row with
  both IDs. Revoking that person removes both approvals and ends every session together, instead of
  leaving them in through the other one. Pending invites no longer repeat their ID as a name, and
  the dialog's small text, small targets, nested card and lost focus after Revoke are fixed.

- A web chat remembers what its earlier requests did: the pages, search results and tool results
  they read go with each reply to the next request, as the desktop chat keeps them. Each web
  request runs in a fresh worker, which rebuilt the conversation from the requests' and replies'
  words alone, so a follow-up searched and read the same pages again.
- A follow-up about what the conversation already read no longer searches earlier conversations
  first. Asked what a page read in the web chat said about a name on it, Jarvis searched other
  chats for the name before answering. A search of earlier conversations for words the
  conversation's own results already hold is now pointed to them; asked again, it runs. Three new
  tool-benchmark cases ask such a follow-up.
- Reading an earlier session back says when it showed the whole session, and that asked for more,
  Jarvis says there is none and asks what to look into. Asked to keep digging into a session it had
  read whole, Jarvis searched it again and again, or searched the web for a place and month nobody
  named. The tool benchmark's stub of that search now answers as the real one does: each session by
  its own tag, and only for the words it was asked.
- A spoken follow-up about a page Jarvis read no longer reads it again: speech now keeps earlier
  requests' tool calls and results, as the chat does (`agent.memory_detail` is `full`). Before, it
  read the page again in 7 of 9 runs of such a follow-up.
- A web chat opened again shows the context its last request measured, not a guess from the
  chat's words. The guess left out the instructions, the tools and what earlier requests kept, so
  a chat whose requests carried 15k tokens showed under 1k until the next reply.
- A search or page read an earlier request already made, whose result the conversation remembers,
  is not run again the first time a request asks for it: the model is told the result is above. A
  live follow-up opened the same page again though it had that page's text. Asked again in the same
  request (the owner wants a fresh look), it runs.
- `web_read` takes `find`, the words for the part of a long page the model needs. A long page gives
  only its parts that match the search that found it, so reading it again gave the same parts, and
  the model read the same page over and over, searched again or opened it in the browser for a
  section the first read left out.
- `web_read` and `reddit_read` take a result's number beside the address or post id it stands for;
  they refused that pair before, which cost the model a call to read it again. A pair that names
  two different things is still refused, and says so.
- A page that answers 202 (a bot check holding a client back) is read in the headless browser, as a
  403 already is.
- A web chat's worker logs to the profile's own log files (`jarvis logs`); its standard error went
  nowhere. A browser failure Jarvis cannot name is logged there in the browser's own words, so the
  bare "the browser couldn't open that page" (nine times in a week) can be looked into.
- A web chat plans its memory and compaction with the window the model server serves. It used the
  web profile's own `strata.context`, 49,152 tokens by default, so a server started with a larger
  window gave web chats none of it.
- A link to a chat that is gone opens the home page and says nothing. It showed "This chat could
  not be found." before.

- A large workspace download in the web chat reaches a slow line whole. The server wrote a body in
  one call, and Python counts a socket's timeout over all of it, so an 11 MB file read at about
  100 KB/s stopped at 7 MB after a minute. The Files view now shows how far a download has got, and
  keeps the file's link until the browser has saved it.

- A reply is never cut off at the length one answer may take: the model is asked for the rest in
  another answer, joined to what it wrote, up to 12 parts, and the reply streams on from where it
  stopped. A long researched answer in the web chat ended mid-word with "That is as far as one reply
  goes." before.
- The web chat streams the reply as the model writes it. The worker gave the agent no hook that
  starts a reply stream, so the whole reply arrived at the end and the page played it back in a few
  big jumps. A line the spoken reply holds back (one that reads like a claim of an action, such as
  "added macOS" in a list of a game's updates) now holds back only speech, not the page.
- A call with a wrong argument name is told which arguments the tool takes, and the web chat's step
  log shows the arguments it was given and why it was not run, instead of a bare "Not run". The
  todo list's own calls no longer show in the step log as JSON: the list is shown docked.
- The web chat's todo list sits above the message box while its run goes on, and back in the reply
  once it ends; the "Coding" badge in the header and the mobile options is gone (Jarvis still switches
  the chat's mode by itself).

- `web_read` reads pages it gave up on. A site that challenged Jarvis's HTTP/2 with a 403 is asked
  again over HTTP/1.1, which many answer. A page sent without a content type is read by what it holds,
  and an API's JSON answer is read as text instead of being refused as "not a web page". Where the
  channel offers the browser, a site that still refuses is read in the headless browser, once per
  address; a site that refuses the browser too is not tried there again in that conversation.

- The web chat's "Jump to bottom" button sits centred under the conversation on a wide
  screen too, rather than at the page's right edge, away from it.

- Look-ups of one step that run side by side each show their own time in the web chat's step
  log, not the slowest one's for all of them, which made them look as if they ran one after
  another. `list_dir`, `read_file` and `search_files` now run side by side too, like the web
  look-ups.

- The web chat's step log reads properly: a search shows its words as written, `Search(patch
  notes "Cold Beam")` rather than with backslashes before the inner quotes or a second pair of
  quotes around them (a search without quotes of its own is shown in quotes); the line under a
  search says how many results it listed ("8 results") instead of repeating the query, a page
  read names the page; and the chevron that opens a step no longer wraps onto a line of its own.

- The web chat shows a compaction while it runs: "Compacting the run's notes…" (a long run
  condensing its own work) or "Compacting the conversation…" stays on the working line until it
  ends, where before the page showed nothing until the summary was written. The desktop chat's
  working line says the same.

- An answer that opened with "Done -" is no longer thrown away for "That was not done.". The
  guard against claiming an action that never ran read "Done" as such a claim when only look-ups
  had run: it asked the model again, then replaced a researched answer with that line. Once a
  call of the request worked, a look-up included, "Done" or "All set" opening an answer is read
  as saying the work finished, and the answer after it is what is checked; a reply that is only
  "Done." is still checked as a claim.

- The web chat's message box no longer loses letters typed fast. React wrote back the draft of a
  keystroke whose render had not landed yet, so a letter here and there went missing from what was
  sent. The box now keeps what is typed and is set only when the page changes the draft itself
  (cleared on send, a slash command, dictated words, a queued message to edit).

- Long runs no longer slow to a crawl once they fill the model's window. Old tool results were
  cleared just enough to fit, so nearly every later step changed an early message and the model
  read the whole conversation again: about 14 s a step instead of 1.4 s. A clear now leaves a fifth
  of the room free, and the steps after it read only what is new.

- An answer that opens with "Done -" after a look-up is spoken, and shown in the web chat, as it
  is written. The streaming check read "Done" as a claim of an action and held the whole answer
  back, voice and text, until it was finished, so a long answer was heard only at its end.

- Pages open in the browser again where they failed with "the browser couldn't open that page".
  Two causes: the web chat's sandbox allowed 256 tasks, and the headless browser with its proxy
  needs about 500 while a page loads, so the proxy could not start a thread for a connection; and
  the proxy held all 48 connection slots with tunnels Chrome kept open for reuse, so after a few
  pages the next one was turned away. The sandbox now allows 1,024 tasks and 4 GiB of memory with
  no CPU quota, a tunnel quiet for 2 s gives up its slot to a new connection when all are taken,
  and a page that still fails says why (no answer, a name that does not resolve, a load that did
  not finish).

- Web chat replies are parsed as CommonMark with GitHub's tables (markdown-it). A numbered step now
  keeps its code block, and Copy gives code that runs. The following now render as written: `C#` in
  a heading, escaped `\$`, `$50k-$80k` as money, `$n$` as math, bold inside italics, entities,
  `<sub>`, `<sup>`, `<u>`, `<mark>`, footnotes, `1)` lists, one-column tables, and pipes inside code
  in a table. Math is typeset by KaTeX, loaded only when a reply holds a formula. Tables fit the
  reply's width with a fade where they scroll, and a right-to-left reply's lists, tables and callouts
  run right to left. Diagrams stay readable and keep every arrow, charts fit phone screens and take
  slightly malformed data, and short commands and text sketches lose their line numbers. The local
  preview (`--local`) now draws replies as the signed-in chat does. CI now runs the web UI's tests
  and fails on a built file left uncommitted.

- Song words, poems and lists are no longer cut as "repeating myself" (#70). Only a reply that ran
  into the reply limit while repeating the same lines right up to it is cut as a loop. A reply the
  model ended itself is kept whole, however often its hook or chorus comes back. Spoken, a hook
  sung many times no longer holds the rest of the song back until the reply is written, and
  lines without a full stop are spoken as they come.

- One repeated tool call no longer ends the work. The model is told to use the result it already
  has, and the request goes on. It must answer only after two messages in a row in which every
  call was a repeat.

- In the web chat, the Hebrew and Arabic thinking timers use
  the page's own type instead of the code type, which has no Hebrew or Arabic letters and spaced the
  line unevenly. The phone's bottom tabs read at 11 px, up from 10.5 px.

- The tool and register benchmarks sample at the temperature of the `--config` they are given, as
  Jarvis does with that config, and say in their result which temperature they ran at (#159). They
  used the shipped default whatever the config said.

- The web chat no longer shows a browser's own error words ("Load failed", "Failed to fetch") when a
  connection drops: every error line uses plain words, and playing a reply whose audio download
  dropped tries once more by itself before saying anything.

- The Omarchy bar module shows a robot with a slash when Jarvis is not running, and a confused robot when
  the status check times out or reads something it cannot parse. The two glyphs were a calendar with a padlock
  and an angry robot.

- A reply with a refrain is no longer cut short as a loop. Jarvis cut a reply at the third time
  any sentence came back, so a poem's or a song's chorus, or a list where one line recurs, ended
  in "I was repeating myself, so the rest is left out." A reply is now cut only where it writes
  the same sentence, or the same group of up to 12 sentences, more than four times in a row, or
  one sentence more than ten times in all. Finding where sentences end also no longer slows down
  as a reply grows.

- Jarvis's note on a cut reply ("I was repeating myself…", "That is as far as one reply
  goes…") is set apart from the answer, in an italic paragraph of its own. It was joined to the
  answer's last line, so it took that line's formatting and read as part of a quote, list or
  code block. A code block the cut left open is closed before the note. Speech says it as before.

- Long-term memory no longer refuses to open, now and then, while other front ends write it
  at the same moment ("the memory file changed while it was opened"). Its check that SQLite
  holds the right file took a descriptor that another thread had just closed and reused for
  another file as a swapped memory file.

- Web chat's browser opens pages again. Each profile's sandbox shows only the libraries its
  programs need, and it left out the ones NSS opens while Chromium runs, so Chromium stopped as it
  started and every `browser_open`, `browser_screenshot` and `browser_preview` failed. A page
  that builds its text with scripts, which `web_read` finds empty, can be opened in the browser
  again as intended.

- A web chat's title is no longer written in a script its first question doesn't use: the
  model sometimes titled an English chat in Chinese. Such a title is dropped, and the chat keeps
  its first-message label.

- Web chat's prompt no longer speaks of singing, which web chat never offers. Its rule about not
  singing made Jarvis answer people asking for a song's lyrics that it can't sing.

- Web chat steering and queueing work with **Speak replies** on. A reply used to count as running
  until its speech was made, often 10 to 20 seconds after its text was done: words steered then
  could no longer join it and were sent later as a new message, Stop and Esc did nothing, and a
  queued message waited for the speech and then cut it off. The reply now ends when its text is
  done and its speech plays on; queued messages go out at once and are heard after it. Words
  steered while a request waits in line join it, steers reach the server in the order typed, and a
  thinking effort chosen while a reply runs is no longer reset when the reply is saved. A spoken
  reply that starts over (a later step's answer, or one given again for steered words) is spoken
  from its start instead of losing its first words, and only that answer is kept for **Play**.

- Reading a web page no longer fails with "the page has no readable text" on a listing page (an
  index of articles or releases): when no one main text stands out, the reader keeps the page's
  shown entries instead. Pages that build their text with scripts still need the browser.

- A long web chat stays quick turn after turn: Strata now keeps each chat's whole conversation
  between turns, where before it read the chat's history again on every turn. The web chat no longer
  marks Strata's pinned prefix, which Strata never drops; idle chats are evicted first, and a new
  chat's first turn reads the prompt once (about 2 to 4 s).
- Replies in the chat window no longer slow down after a while of switching between it and the voice.
  Strata never drops a prompt that holds Jarvis's pinned prefix, and with its default 4 slots it soon
  stopped keeping any new one, so each switch read the whole prompt again (4 to 6 s). New
  `strata.conversation_cache_slots` and `strata.conversation_cache_min_tokens` pass Strata's
  `--conversation-cache-slots` and `--conversation-cache-min-tokens`, and `jarvis doctor` shows them;
  16 and 2048 suit Strata's Qwen engines (docs/configuration.md).
- A long web chat request no longer loses its later steps: progress ticks have their own
  budget at the sandbox boundary instead of sharing the steps' 200 events.
- The web chat's **Memory** tab now also lists the instructions Jarvis keeps on how to act (what
  `remember` saves), each with its own **Forget**. Before, a successful save of an instruction
  never showed in the tab. The steps of a reply now name memory and instruction steps instead of
  "Using a tool", and an instruction already kept is not kept a second time.

- Jarvis Chat shows a maintenance message if it can’t reach the backend while opening.
  The page no longer displays the browser’s network error.

- Deleted browser chats are no longer indexed or recalled by Jarvis: deleting one or more chats
  moves their transcripts under `transcripts/deleted/` (and orphaned transcripts from earlier
  deletions are archived before a turn), keeping records on disk while hiding them from the
  earlier-session index and `search_transcripts`; both the earlier-session index prompt and
  `search_transcripts` description now instruct Jarvis never to reference or search earlier
  sessions unprompted.

### Security

- After Jarvis read a file, a listing or a page, a change to a file that you did not name is compared with everything it
  read, also the lines of a search and the text of files it listed or opened. The files of one project in Jarvis's own
  folder may name one another. In a request that read more than 1,000,000 characters, only what you named is changed. When
  Jarvis refuses, name the file in full, with its ending
  ([ADR 0042](docs/adr/0042-outside-text-steers-no-side-effect.md), amended).
- A key with a control character inside is masked. The character hid the key from the mask and was then left out, so
  the whole key was shown. The password in an address without a user name (`redis://:password@host`) and a quoted
  password of several words are masked to their end, too. A login that a long line of the log was cut in is masked
  before the cut.
- A computer signed in to your Jarvis Web could name a file or a web address as a picture in its model call, and your
  model server opened it on your PC. A call may now hold only text and the pictures themselves, and only settings that
  a client needs: it can no longer set anything of the model server, such as `strata_*` or `id_slot`.
- Jarvis Web follows no link inside a profile. A profile's worker that was taken over could have left one in place of
  a file or folder, so that the server, which works outside the sandbox, read, changed or deleted another account's
  chats, memories, settings, transcripts, recordings or Spotify login. The worker also no longer sees its profile's
  chats, and cannot replace the folders with its settings, memories and transcripts.
- `watch_video` never writes through a link that a taken-over video downloader left in its folder. Before, such a
  downloader could make Jarvis overwrite any of your files on its second try. Every try now gets a folder of its own, and
  an address with a space, line break or other control character is refused.
- A download no longer waits forever when the downloader left a pipe in place of its file.
- An address with a line break, met on a page, is no longer opened later in place of the clean one.
- A command that still runs in the background can no longer make the next `run_command` open another folder of yours, by
  putting a link where a project inside its own was, or where a tool folder of `[coding.shell] tool_paths` was. This
  needs bubblewrap 0.10 or later; an older one runs nothing.
- A search no longer shows lines of a file in your workspace that has a second name elsewhere on the disk, when the
  workspace is outside your home folder. Reading or changing such a file was refused already.
- The CLI no longer deletes a remote file, changes a site or plays music under a name that only a web page or another
  outside text gave, not even after a yes. Say the name yourself and it does. Jarvis on the PC already worked this way.
- The CLI saves no note from a request with a picture unless you wrote the note's words yourself, because the words in a
  picture cannot be compared with it.
- ONNX Runtime's usage reporting is off in Jarvis. Microsoft's library, which runs the voices and the wake
  words, came with it switched on: it kept a device ID and a queue of events in
  `~/.cache/Microsoft/DeveloperTools/.onnxruntime` and could upload them. The events name the system, its
  version and the program's path. You can delete that folder.
- A request heard in PC audio, or a scheduled one, can no longer start a request of its own with
  `jarvisctl --print`. Before, only the short form `-p` was refused.
- Bash in the browser chat runs under a seccomp filter (#156): io_uring, the kernel key rings, BPF,
  userfaultfd, perf events, `AF_VSOCK` sockets and new user namespaces are refused, so a tester's
  command cannot reach those kernel interfaces. C, Node and npm, Python and .NET work as before.

### Changed

- New Jarvis Web sign-ins last 14 days instead of 24 hours. Sign-out and revocation
  still end sessions immediately.

- Browser chat streaming speech, TTS latency, live steps, and speech-to-text diagnostics:
  with **Speak replies** enabled, `/api/send` synthesizes and streams sentence-by-sentence WAV
  chunks in parallel with model generation (`StreamSpeaker`) for gapless Web Audio playback as text
  arrives while caching the combined WAV for later replay; pre-warms installed Kokoro and BlueTTS
  ONNX sessions in the background at webchat startup and synthesizes Kokoro replies directly
  without unused word-alignment overhead; relays live tool steps and progress events from the
  sandboxed worker into the reply stream (shown inline before text arrives and as a collapsible step
  summary once the answer starts); and displays the active speech-to-text model name (stripped of
  host paths) in **Diagnostics**.
- Browser chat typography and full-site mobile ergonomics overhaul: replaces Inter and JetBrains
  Mono with self-hosted variable **Schibsted Grotesk** (display/headings), **IBM Plex Sans** plus
  on-demand **IBM Plex Sans Hebrew** (UI/prose), and **IBM Plex Mono** (code/data); tightens
  mobile header (`48px`), bottom tab bar (`55px`), and touch hit-area expansion (`.hit-expand`)
  across Chat, Files, Memory, Voices, and dialogs; moves active **Coding** / **Speak** pills into
  the thumb zone above the composer with one-tap dismissal; compacts the mobile side drawer with
  swipe-left dismissal, top-bar theme toggle, and a balanced two-column utility grid; prevents
  iOS Safari focus auto-zoom with `16px` mobile inputs across the site; and overhauls the owner
  **Whitelist** dialog and `/api/access` endpoints with pinned status feedback, refresh, status
  filters and search, linked-provider / cross-provider owner protection, inline destructive
  confirmation, duplicate-approval detection, and HTTP 404 responses on unknown revocations.
- Browser chat responsive and mobile UI redesign across phones (320px portrait and short landscape
  viewports), tablets (`768px`–`1023px`), and desktops (`1024px+`): moves the persistent sidebar
  breakpoint to `1024px` (`lg:`) with a slide-over drawer on tablets, fixes mobile header titles
  to reflect the active tab, upgrades the four-tab mobile bottom navigation bar and compact
  landscape chrome, docks the empty-chat composer to the bottom on phones above symmetrical
  starter cards, renders **Voices** as an audition-first grouped list on phones with separate
  non-nested slot controls and a sticky unsaved-changes bar, adds scrollable bottom-sheet bodies
  under sticky dialog headers, preserves table/code word wrapping inside `.reply-prose`, adds
  tap-to-inspect chart tooltips and stacked mobile donut legends, and enforces touch-friendly
  controls and safe-area insets (including `/terms.html`).

### Fixed

- Browser chat fixes workspace file tool schemas and guides to target `/workspace` instead of `~/`,
  allows `browser_preview` at `/workspace` root, relays `browser_screenshot` images into chat
  replies, persists validated Reddit thread and image search admissions across turns, aligns normal
  turn timeouts (90s) with the worker sandbox limit, drops unavailable desktop-only tools and OS
  skills (`pc.md`, `os_skill`, `read_jarvis_file`, `forget_conversation`) from web prompts, and
  scopes `about_jarvis`, persona wording, and memory hints to the isolated browser profile without
  exposing host paths or internal overrides.
- Browser chat restricts `browser_act` to local `browser_preview` sessions in Coding mode (keeping
  public web browsing read-only), raises workspace `run_command` timeout to 30 seconds with
  `--nofile=512` and `CI=1`, trims `git`, `perl`, `ruby`, and `sqlite3` from the sandbox `/usr`
  view while adding allow-listed slots for `.NET`, Rust, Go, and language linters/formatters when
  installed under `/usr`, and instructs Coding mode to run available lint, type, build, test, and
  preview checks before finalizing output.
- Browser chat reply formatting fixes stray `!` rendering on Markdown image syntax (showing a safe
  link chip without fetching remote images), preserves links with title attributes and
  `<https://...>` autolinks, handles fenced code info strings and code blocks inside blockquotes
  and callouts, keeps indented continuation lines attached to list items, handles pipes inside
  inline code and `<br>` tags in Markdown tables, extracts table links into the Sources bar,
  exports plain text in table CSVs with unit-aware numeric sorting, avoids misparsing price ranges
  (such as `$5-$10`) as math or `2*3*4` as italics, fixes multi-line comments/docstrings in syntax
  highlighting, hides misleading line numbers on diffs and text diagrams, keeps live-streamed code
  blocks expanded when streaming completes, and enforces left-to-right display math in RTL chats.
- Browser chat flips the composer and search inputs in RTL languages (such as Hebrew) so action
  buttons sit on the left opposite the cursor, applies the same softened focus ring to search and
  dialog inputs as the composer, isolates inline links with logical spacing and mirrored external
  link icons, and falls back to SearXNG image thumbnails when a primary image host times out or
  refuses a fetch.
- Browser chat hardens OAuth flow pools (separating sign-in from bound flows), per-profile speech
  concurrency (`429`) and pending clip caps, capability dropping (`--cap-drop ALL`) in workspace
  commands, daemon handler threads, SQLite schema cache device keys, and static-site HSTS headers.
- Browser chat serves `HTTP/1.1` with RFC 9112 `Transfer-Encoding: chunked` on streaming replies
  and a 60-second response write timeout, preventing truncated responses behind reverse proxies.
- Browser chat isolates inline code (`dir="ltr"`, `unicode-bidi: isolate`) and uses logical list
  indentation with per-block `dir="auto"` so mixed RTL (e.g. Hebrew) and English replies align
  and punctuate cleanly.
- Workspace file previews strip UTF-8 BOMs so BOM-prefixed Markdown files open cleanly as text.

- Browser chat distinguishes a tester's workspace from the computer running Jarvis and its
  operator's files. This changes how replies address the user, not which tools can act.

- Browser chat shares specific image result links instead of site homepages and can use
  monospaced ASCII diagrams and graphs when they help explain an answer.

- Browser chat centers the prompt text against its controls, gives the home screen more
  room, and keeps completed reply timings out of the composer footer.

- Browser chat follows a new prompt and its streaming reply, without pulling readers back
  down when they scroll up. The context meter sits at the right of the composer footer, and
  tokens per second are shown on the reply rather than repeated in the footer. The empty chat
  hides the meter, and the prompt field has clearer text and control outlines.
- Browser replies honor word streaming and block display when the network batches updates
  together, instead of jumping straight to the final text.

### Added

- Browser chat native visual capabilities (pure React + SVG, strict CSP-safe with zero `innerHTML`):
  interactive `chart` JSON blocks (bar, horizontal bar, line, area, donut, and scatter with
  hover/keyboard tooltips, Data/Source views, CSV copy, lightbox expand, and PNG/SVG export),
  vector `mermaid` diagrams (flowcharts, sequence diagrams, state diagrams, pie charts, and
  timelines with Diagram/Source views, lightbox expand, and PNG/SVG export), structured LaTeX math
  rendering (stacked fractions, superscripts/subscripts, radicals, matrices, and Copy LaTeX),
  dedicated tight-leading ASCII/box-drawing diagram cards, inline hex color swatches, `<kbd>`
  keycaps, collapsible `<details>` disclosures, upgraded responsive reply-image galleries and
  lightbox (captions, multi-image arrow navigation, zoom toggle, and download), and inline raster
  image previews in the **Files** tab.

- Live browser tab title, status favicons (`/mark-busy.svg`, `/mark-ready.svg`), and opt-in
  browser notifications in Accessibility settings while Jarvis works on a prompt.
- Serve browser chat over HTTPS with HTTP/3 and TCP fallback when enabled.
- Let browser chat Coding commands use a public-only HTTP proxy and give the written agent a fresh
  headless browser for each request when agent-browser and Chromium are available.
- Configurable **Sending while replying** mode in browser chat Accessibility settings (default
  **Steer** to interrupt and redirect immediately, or **Queue** to send once the current reply
  finishes, with cancel and **Steer now** controls).
- Edit regular UTF-8 workspace text files directly in browser chat's **Files** tab (`POST /api/files/save`)
  with a line-numbered syntax-highlighted editor, extension-based highlighting, live cursor/selection
  counts, revision-checked atomic saves (`Ctrl+S`), unsaved-change protection, and an optional safe
  **Preview** toggle for Markdown files.
- Pre-generated static MP3 voice demo clips (`/voice-demos/<voice>.mp3`, generated via `jarvis say` and
  `tools/generate_voice_demos.py`) for instant voice previews in browser chat Profile settings without
  on-demand Kokoro synthesis on the backend.
- Self-hosted Inter Display, Inter, and JetBrains Mono fonts (OFL-1.1), Canopy-aligned Midnight dark
  and crisp silver/gray light palettes, horizontally aligned Discord/Google sign-in buttons, sliding
  segmented control animations, full skeleton loading states on refresh, and refined interactive states
  across browser chat.

- Browser chat displays pictures returned by the image tool. Click a picture to enlarge it.

- Browser chat UI rebuilt in React, TypeScript, Tailwind CSS, and shadcn/ui (`webchat-ui/`, built with
  Bun into `src/jarvis/webchat/ui/`) with a neutral monochrome palette, centered zero-shift topbar tabs,
  dedicated mobile navigation and bottom sheets, interactive code/table/callout/checklist reply cards,
  configurable streamed or block-by-block reply delivery (`/display`), skeleton loading states, an
  anchored context-window popover, sign-in linking and Spotify in Settings,
  and curated top-2 female / top-2 male voice picker cards with previews.
- Owner-only **Whitelist** management in browser chat (`/api/access`, `/api/access/allow`,
  `/api/access/revoke`, and the **Whitelist** page) to approve or revoke Google emails and
  Discord IDs and inspect each account's invitation date, join date, last seen time, and last activity.
- Raised `persona.personality` maximum length from 2,000 to 4,000 characters and kept Jarvis's name
  fixed in browser chat profile settings.

- Browser chat approves Discord by user ID and Google by email. Matching verified emails
  allow either sign-in. Link both accounts in Connections to open the same profile.

- Browser chat has a Memory tab: the long-term memories Jarvis keeps for the profile, newest first or
  found by a search, with what each is found by and when it was saved and recalled. Forget one or
  several at once; a memory changed since the list loaded is kept and reported. The forgotten numbers
  go to the profile's audit log, never their words.
- Select several chats in browser chat's list and delete them together (their transcripts stay, as
  the terms say).
- Rename a regular workspace file in browser chat's Files tab without overwriting another entry.

- Browser chat with Discord sign-in, an operator-managed tester allowlist and private conversation history.
  Requests wait in a first-come line while the model is busy, and the page shows the place in line. Testers
  can speak a message (Voxtype) and hear replies in their profile's voice (Kokoro). A diagnostics panel shows
  the model, the line, speech and the workspace. Each chat keeps a desktop-format transcript and its
  recordings in the profile. Testers must accept the terms of use before they can chat.
- Browser chat testers can delete a chat from their list (its transcript stays, as the terms say), and
  can open other chats or start a new one while a reply runs; a dot marks the chat that is replying.
- Testers can attach images to a browser chat message when the model reads pictures. Each image is
  checked and saved again without its metadata. It waits outside the profile's sandbox until it is
  sent, then is kept once with the chat's transcript. Uploads are rate-limited per profile. The terms
  of use list attached images, so testers accept them again.
- Use `jarvis profile` to select Live or Sandbox. The new selector defaults to Live.
- Jarvis downloads a video, or only its sound, from an address you give it (`media_download`), into
  `~/Downloads` in the background, and says or shows when it is done. Only an address in your own words of
  the request is taken, never one from a page, a file, PC audio or a scheduled job. The system's `yt-dlp`
  runs in a capped scope and a sandbox with no network of its own and none of your files or settings, and
  reaches only public addresses, through a proxy of its own with a byte cap. No playlists, live streams or
  anything over three hours. Adapted from the shorts studio's downloader.
- Jarvis speaks 3 dB louder while another program plays audio, so a reply is heard over music, a video or a game.
  The whole sentence is raised by one factor, less where it would clip, and other programs' volume is never
  changed. Adapted from the shorts studio's speech-over-music mixing.
- `jarvis say` speaks text into a WAV file in a Kokoro voice or blend, and with `--timings` writes each word's
  and sentence's time to a JSON file, from the voice's own phoneme durations: words espeak runs together, numbers
  said as several words and contractions each keep their own time. For narration and captions made outside
  Jarvis, such as a video's voice; it plays nothing and needs no service.
- A blend of Kokoro voices is a voice of its own: `audio.voice = "kokoro:bf_emma*0.6+af_nicole*0.4"`, or
  `jarvis voice 'bf_emma*3+af_nicole'`, speaks with the weighted mix of two to four listed voices at their
  weighted level and with the accent of the heaviest, so Jarvis can have a voice no one else has without
  another model. Singing uses it too.
- Ask Jarvis to talk faster or slower and it changes its speaking speed (0.5 to 3 times the voice's own pace),
  saved in `audio.speech_speed` and kept when you change the voice. Before, it had no way to, and a request to
  say something "as fast as you can" was answered by repeating the words.
- Jarvis says what it is doing during research in its own words (#120): a web or Reddit look-up may carry one
  short line the model wrote ("Most people like them, so I'm checking what they say about back pain"), said while
  it runs, in the style you set. It takes a fixed working line's place and is never said over the answer, and not
  at all for a scheduled request or one heard in PC audio; a step without one gets the fixed lines as before. A line with
  an address or markup, or one that claims something was done that was not, is not said, and the audit log marks
  a line written after a page or thread was read with where that text came from.
- Research as deep as you ask (#120): when you ask it to look deeper, the model searches with `depth` thorough, and
  that request may then make `agent.thorough_lookups` look-ups (15) in `agent.thorough_seconds` (300 s), with as
  many more model calls and tool calls; other requests keep `max_lookups` (5) and `max_seconds`. The voice's
  first model call grows by about 250 tokens ([ADR 0045](docs/adr/0045-model-narrates-its-research.md)). A simple request is
  still one look-up: the prompt asks for only what the request needs, and depth only when you ask for it.
  Parallel look-ups share the same per-request limit.
- The chat shows a reply from the model's first words, typed out smoothly as it is written (`chat.reply_text =
  "animated"`, the default) or each piece whole as it arrives (`"instant"`); `/config` sets it under Chat. It
  keeps up with the model, a moment behind at most, shows the rest at once when the reply is whole, and draws
  frames only while words are left to show. Before, a reply showed a sentence (or a first clause) at a time: the
  agent passed the window only sentences that had passed the checks for speech, and held a reply's start until
  its first clause ended in case it opened with "Sure!". The window now gets the words as they stream
  (`Hooks.preview`), still without a call written as text, and the final reply takes their place as before.
- The wake word has the model read the conversation ahead (#91): at the microphone's wake word, after the
  prewarm, the model reads the prompt, the tools and the remembered conversation as the request will send
  them (`conversation_primed` in the audit log), while the request is said. Before, every spoken request
  read the whole remembered conversation again before its first word, 600 to 7,200 tokens (0.6 to 6 s),
  since the conversation is remembered in a form the model's checkpoint cannot continue. The request's
  first model call waits for a read still under way; a plain command does not. `voice_timing` gains
  `audio_s`, `stt_runs`, `model_cached`, `primed` and `first_read_tokens`, and `tools/audit_stats.py
  --latency` prints the numeric ones.

- Structured logs (#126): beside the journal, Jarvis writes every log record as one JSON line to
  `~/.local/state/jarvis/logs/<local date>/<HH-MM-SS>-<command>.jsonl` (folders 0700, files 0600), one file for
  each run of the voice service, the chat, `jarvis acp` and `jarvis ask`. A record has a local timestamp with its
  offset, the level, logger, message, command, process and thread, and, inside a request, its id, session,
  channel (`voice`, `chat`, `acp`, `ask`) and source (`mic`, `pc`, `typed`, `job`); a traceback and any extra
  field are kept as keys, and token-shaped secrets are masked as in the audit log. A file rolls over at
  `logging.max_file_mb` (10) and at a new local date; the date folders older than `logging.keep_days` (3, today's
  included) are deleted when a command starts logging and at each rollover, never on a timer, and no thread is
  added. `logging.level` and `JARVIS_LOG_LEVEL` set the level. `jarvis logs --files` reads them (`--since`,
  `--level`, `--request`, `--limit`; with `--agent` one line of JSON), and `jarvis forget --everything` and
  `/forget all` delete them. The audit log is unchanged. What they hold is in docs/privacy.md.
- A voice library to train on (#125, [ADR 0044](docs/adr/0044-voice-library.md)): with `audio.keep_request_audio`
  on (off by default), every activation keyword heard at the microphone or in PC audio is kept as a wake
  recording and a request recording sharing one id (see Changed), with a JSON file beside them (where it was
  heard, the wake word and its scores, the time, the session, how it ended and the transcript as its label) and a
  line in that day's `index.jsonl`, in `~/.local/state/jarvis/voice-library/`. It is written on a thread of its
  own after each activation and never slows it, is capped at `audio.request_audio_max_gb` (5 GiB, the oldest go
  first), is not expired by `privacy.keep_days`, and `/forget all` and `jarvis forget --everything` delete it.
  `tools/voice_library.py` exports wake positives, hard negatives in your voice and a speech-to-text set from it,
  in the wake retrain's layout.
- A sandbox environment beside `live` (#116, [ADR 0043](docs/adr/0043-sandbox-environment.md)), for letting
  other people try Jarvis without touching yours. It has its own config folder
  (`~/.config/jarvis/sandbox/`) and state folder (`~/.local/state/jarvis/sandbox/`, mode 0700): memory,
  persona, owner details, skills, reminders, notes, conversation, transcripts and audit log, all empty at
  first and none read from yours. The model server, the microphone and speakers and the downloaded models
  stay shared; the sandbox never manages the server (`setup`, `start`, `update`, `model` and `unload` refuse
  in it). Switch by asking Jarvis (the new tool `switch_environment`, in the `jarvis` group) or with
  `jarvis env [live|sandbox]`; only your own request switches, never PC audio (granted or not), a scheduled
  job, a request made just after PC audio played or one that read outside text. Each switch is audited in both
  logs, the voice service restarts once idle, the choice (`~/.local/state/jarvis/environment`) survives a
  restart, and `jarvis status` and the chat's footer show the environment. A window open across a switch
  refuses requests until it is opened again. New: `Operation.contained`, declared on web search and read,
  Reddit, image search and show, the memory tools, notes and reminders, persona, voice and owner-detail
  changes, `think_harder`, `sing`, `read_skill` and the plain reply. In the sandbox a request heard in PC audio
  with no grant runs those, `set_persona` included: a caller may set the sandbox's own style, and a language
  only when the words of that request name it (#117's rule, read from what the request said); everything
  else, and every serious call, is refused to it as in live, and in live nothing changes, PC audio still
  cannot change how Jarvis talks. A caller's words that reach a web search in the sandbox leave the PC as any search does
  ([privacy](docs/privacy.md)). The new tool adds 173 tokens (measured, with its description) to the tool list when its group is loaded
  (the voice's first call grows by 173, 17,544 to 17,717; see `tests/test_prompt_size.py`).
- The sandbox's memory and past sessions are its own, and live can read them (#116, ADR 0043): the sandbox
  keeps its long-term memory and its session transcripts in its own state folder and reads none of live's.
  `search_transcripts` and the prompt's index of earlier sessions read only the sandbox's there; in live they
  read both, each result marked `(live)` or `(sandbox)`, the sandbox's as outside text that cannot steer a
  tool. Run in live, `jarvis forget`, the chat's `/forget all` and `privacy.keep_days` also delete the
  sandbox's transcripts; in the sandbox they cover only its own.
- The sandbox is closed further after a security review (#116, ADR 0043, amended 2026-12-03). In the sandbox a
  request heard in PC audio, granted or not, may use only the contained operations and four reads that touch
  nothing of the PC (`calculate`, `time_now`, `weather`, `stay_quiet`): before, only a side effect was held
  back, so a read-only tool (`read_file`, `list_dir`, `search_files`, window and process lists) read the PC, and
  a grant opened the PC's own tools to the caller. The sandbox's file tools read only Omarchy's own documents
  and write nothing: its default read roots held your home folder and its workspace was live's. A caller heard
  in PC audio (in live too, with no grant) cannot send a web, Reddit or picture search once the request read a
  file, a command's output or an earlier session: private text no longer goes into a query. In live the
  one change is that last refusal. A memory a caller saves is kept as outside text, and a persona style or a note
  left from PC audio reaches the prompt marked as theirs, no order to use a tool. A switch of environment also
  needs your own words naming it (`sandbox` or `live`), so stored text cannot steer one. In live, after an earlier
  session's text was read (the sandbox's included), a call that names no target (forgetting a memory by its
  number, cancelling a reminder, a media or window call) is refused unless your words in that request ask for it.
  Also: in the sandbox `jarvis stop` and `jarvis restart` touch only the voice service, never the shared model
  server's profile; the chat's `/model` and ACP's coding start refuse there and no coding mode is offered; the
  voice service follows a choice by itself, and `jarvis env <choice>` again finishes a switch it has not followed;
  a switch into the sandbox is refused, and a sandbox found holding a link is left for live, when its folders
  hold a symbolic link; a window left open across a switch gets none of the other environment's announcements.
  Known limits (ADR 0043): `sing` and `set_voice` still start the owner's installed audio workers on the
  shared runtime folder, and `set_owner_details` text is not marked as theirs.
- Spoken acknowledgements (#119), on by default: `audio.acknowledge = "spoken"` answers the wake word with a
  short line that names you from `owner.name` ("Yes, Sam?"; no name for a wake word heard in PC audio) in place of
  the chime, and says a short line ("Sure, on it.") half a second into a request that has not started its answer,
  in place of the heard cue. The lines are made ahead in the voice in use, at start and after the voice or your
  name changed, so nothing is synthesized when the wake word comes; the cues play until they are ready. What the
  microphone hears while the wake line plays is cut from the request, so say your request once it ends. Scheduled
  requests and requests heard in PC audio get no request line. `"sounds"` keeps the chimes as they were, and
  `"off"` keeps only the wake chime. `audio.acknowledge` replaces `audio.heard_cue`: config schema 4 turns
  `heard_cue = false` into `"off"`.
- A request you speak that fails (the model or agent errors, or your words cannot be made out) now plays a low
  falling `failed` cue just before Jarvis says so, with `audio.heard_cue`; never for a request heard in PC audio or
  one that runs on its own (#91, V-01). `audio.thinking_sound`, off by default, plays a soft note every few
  seconds while Jarvis works on a request and has said nothing yet; it stops when Jarvis speaks and uses nothing
  while idle (#91, V-02). Both follow `audio.cue_level`.
- `jarvis uninstall` (#118, [ADR 0019](docs/adr/0019-install-and-update.md) amended): stops and disables Jarvis's
  user units and removes them, the Python environment the installer made and its `jarvis` command link, going by
  an install record that `jarvis setup`, the installer and `jarvis update --auto on` now keep
  (`installed.json` in the state folder). An install from before the record goes by the unit names Jarvis
  installs under. It prints all of it and asks for a typed `yes` (or `--yes`); your config, data and model files
  stay unless `--remove-config`, `--remove-data` or `--remove-models` says otherwise, and the source checkout,
  the workspace, Strata and Voxtype's settings are never touched. A second run changes nothing. `--agent`
  answers with what goes and what stays, also before `--yes`.
- The installer links the `jarvis` command into `~/.local/bin` (where no file of that name is), so the README's
  commands work without the checkout's path, and installing and starting Jarvis is one command (`--enable`).
- `jarvis language [list|add|remove CODE]` (#118): lists the languages Jarvis hears, each checked against the
  speech model (Whisper's languages, none but English for a `.en` model, and those of the models in Voxtype's
  catalogue), and the ones it speaks; `add` and `remove` change `audio.transcribe_languages`, refuse a
  language the model cannot hear with the reason, and keep at least one. The chat's `/config` shows and sets
  the same under Listening, with the same check. A shell command the model writes that runs `jarvis uninstall`
  or `jarvis language` is serious, as Jarvis's other commands that change something are.
- Singing in the chat window (#109, [ADR 0018](docs/adr/0018-sing-a-song-the-model-writes.md) amended): the chat
  offers `sing` while the voice service runs. The chat makes the song and hands it to the service, which plays it,
  so one process plays all the audio and the wake word, `jarvis hush` and a pause stop it as they stop a spoken
  reply; the song's words show in the chat while it plays. Without the voice service the chat does not offer
  `sing` and says singing needs the voice. The service takes the song through a new control command,
  `play_song`, from the owner's own user only: it names a WAV the chat just wrote into `songs/` in the state
  folder (mode 0600), which the service checks (that exact folder and name, no link or `..`, size, a 16-bit mono
  WAV within a song's limits), reads and removes at once. A request the owner stopped is refused its next verse,
  the first one too (the chat reads the service's count of stops when a request begins), and so is one whose
  song waited over a minute and was dropped. Esc in the chat stops the request but not a song already handed
  over: the wake word, `jarvis hush` or a pause does. Offering `sing` adds about 1.9 K characters of tools to each
  chat request while the voice service runs, and the chat's prompt start changes when the service starts or stops.
  The voice service sweeps song files a dead chat left behind when it starts. A song dropped for waiting too
  long is audited as `song_dropped` (numbers only).
- A call that outside text steered is refused in code ([ADR 0042](docs/adr/0042-outside-text-steers-no-side-effect.md),
  #98). Once a request has read a page, a file, command output, a skill, Spotify, PC audio or a shared
  picture, a side-effecting call is refused when a path, address, name or text it acts on came from that text
  and not from your words ("That came from a web page, not from you; say it yourself if you want it."), and
  `pc_power`, `pc_volume`, `spotify_set_volume` and `spotify_change_volume` are refused unless Jarvis ran the same
  action for you before the text came in or you said it yourself: the number as digits, with its sign (a +10
  you said does not turn it down by 10), and the action's words. A volume read with no argument is never
  refused. Saying the file, the name or the number yourself always runs it. A value Jarvis reworded (except in
  a request set for later), a browser click and text from an earlier request are not compared. Audited as `tool_rejected` (`not grounded in the owner's words`, `after outside text`). A line a
  search shows, a window title and a process name count as text from outside too; only a path a listing printed
  may be written. Text that only looks different (zero width or soft characters, full-width or accented
  letters) is compared as the same, and a copied order of four words or more is caught. Your words win: after
  a read, a request set for later (`schedule_add` with action `do`) runs when at least half its words are words
  you said in the request, a word with a short ending counting as the same ("shuts" as "shut"), so "read that
  page, then every 5 minutes pause the music" runs, and a page's order the model reworded is refused as the
  page's; one in nobody's words is refused too. Power and mute you said yourself run after a read ("look up
  the weather, then shut the PC down"). Reminders are only compared, so "look it up and remind me" runs.
- `strata.conversation_cache_mib` sets how much RAM Strata may use for the prompts it parks between
  requests (`--conversation-cache-mib`), so a prompt that comes back is not read again from the start;
  `jarvis doctor` shows the budget. `0`, the default, leaves it to Strata.
- `spotify.playlist_changes_by_others`, off by default. With playlist changes on, only your own request
  changes a playlist. A request heard in PC audio under the PC-audio grant, one PC audio played over, a
  scheduled one, or one begun by a note that a question went unanswered is refused unless this switch is on.
- `audio.transcribe_languages` (default English only): speech is heard only in the configured languages, so
  English is no longer taken for Chinese. One language is pinned for the speech model; with several, a
  transcript in a script none of them uses is heard again in the first, and dropped if it still is.
- `read_file` shows Jarvis a picture file (PNG, JPEG, WebP, GIF, BMP) without opening a window, so it can
  describe a picture on the PC instead of guessing from a screenshot of the screen.
- A picture's name in the note beside it is quoted on one line and cut short, so a file's name cannot
  read as instructions; a picture cut short inside its header is refused instead of failing the request.
- Jarvis's instructions tell it to say only what it knows or what a request's tool results, pictures and
  messages showed, and to say plainly when it could not see or read something, never filling it in.

- The chat shows the voice's whole process on its working line (with the voice shown): the wake word heard,
  the words being made out, thinking and each tool, waiting for an answer, speaking and the follow-up window,
  instead of nothing until the reply appeared.
- Long-term memory ([ADR 0040](docs/adr/0040-long-term-memory.md)): tell Jarvis a fact to keep, in any words,
  and `memory_save` writes one line to a private SQLite file in the state folder (`memory.sqlite`, up to 2,000
  memories of 300 characters). `memory_search` finds them by shared words, rare words first, or lists the
  newest; `memory_forget` deletes one. With each request of your own, Jarvis looks your words up and gives
  the model the few memories that bear on them (at most three, 600 characters), for that request only: they
  are not in the system prompt and not kept in the conversation. A new fact is kept without a question; a correction or a deletion asks
  first and names the exact line, and cannot be set to `safe` in `boundaries.classes` (with consent bypassed
  it runs unasked, as every `confirm` does). A text shaped like a key, a token or a card number is refused, the same fact
  is not kept twice, and one close to a kept memory is shown instead of added. Only your own request reads or
  changes it: not one heard in PC audio, a scheduled one or one Jarvis began itself. After outside text a
  change is asked about even with consent bypassed, and that memory counts as outside text when it comes back;
  a correction keeps that mark while the old words or any old topic stay.
  `jarvis memory` lists, searches, corrects and forgets memories at your terminal (`--unused DAYS` lists what
  was not used for that long, `correct --topics` replaces the words a memory is found by), and
  `jarvis forget --everything` deletes the file. No embedding model, second
  agent or new dependency: claude-mem was read again and is not used.
- `open_url`: ask Jarvis to open a web page in your own browser. It opens a result of a search it ran or an
  address you wrote, in your default browser, and asks first; it cannot be set to `safe`. It works only in your own request
  (never one heard in PC audio or run by a reminder), takes only http and https addresses, and opens nothing
  while a fullscreen window is on screen (#90).
- In coding mode `run_command` can keep a command running in the background, such as a dev server started
  with bun: it gets a free port, Jarvis gives you its link while it works, and it is ended by its own systemd
  scope when stopped (`stop_command`), after `[coding.shell] background_max_s`, when the conversation is cleared
  or coding mode ends. One that listens beyond this PC is ended at once.
- Your own details are settings: `[owner]` holds your name, pronouns, birthday and a line about you, empty
  by default and kept only in your config file. Tell Jarvis in any words and `set_owner_details` saves them
  there; the ones set are read into every request. Only your own request can change them, and after outside
  text Jarvis asks first, even with consent bypassed (ADR 0039).
- `spotify.playlist_changes`, off by default: Jarvis no longer adds songs to your playlists unless you turn it
  on. While it is off, `spotify_library` offers only removing the song playing from Liked Songs, a playlist
  change is refused in code, and `jarvis spotify-login` and `jarvis doctor` leave out the playlist-changing
  permissions. Playing and listing playlists are unchanged.
- `audio.keep_wake_clips`, off by default ([ADR 0038](docs/adr/0038-keep-wake-clips.md)): Jarvis keeps the audio
  of each wake at the microphone, with the wake word's score and how the wake ended (`no_request`, `cut_off` or
  `answered`), so the wake word can later be retrained on false wakes. The newest 200 clips stay in
  `~/.local/state/jarvis/wake-clips/`, readable by you only. They expire with `privacy.keep_days` and
  `jarvis forget --everything` deletes them. A wake PC audio heard too is not kept; speaker sound the microphone
  picks up around a wake is saved with it. The tries before a wake that fell short of its score are kept too:
  while idle, Jarvis follows each wake word's score, and a wake brings up to three tries from 1 to 15 s before
  it that peaked between 0.15 and the threshold (about 2 s of audio around each, `near-*` files with `kind`
  `near_miss`, the newest 200 apart from the wakes). Each try is logged at debug level and counted in the audit
  log as `wake_near_miss` (numbers only, at most one every 5 s). `tools/wake_clips_export.py` lists the clips
  and copies them for a retrain.
- Jarvis remembers earlier sessions ([ADR 0037](docs/adr/0037-memory-across-sessions.md)): the owner's own
  requests' prompt lists the newest eight by date and the owner's own first words in each (never a paste), the
  same for the whole conversation, each with a short tag, and `search_transcripts` finds what was said in them;
  given a session's tag it reads that session's requests and replies, newest first, as much as the channel's
  tool-result room holds. Neither reaches a request
  heard in PC audio, a scheduled one or one Jarvis began itself; what a search finds counts as private and outside
  text at once (`transcript`). Inspired by claude-mem's progressive disclosure; claude-mem itself is not used (a
  coding-agent plugin with a second agent and a hosted model).
- Session transcripts, kept the way Claude Code keeps its sessions ([ADR 0036](docs/adr/0036-session-transcripts.md)):
  one JSON Lines file per session in `~/.local/state/jarvis/transcripts/`, written as it happens, by voice and in
  the chat, with every request and its pictures, the model's thinking, words and tool calls, each tool's whole
  result and the reply. Requests heard in PC audio are left out, and what a tool heard there is kept as its
  length; token-shaped secrets are masked as in the audit log. Asked about itself, Jarvis says sessions are kept,
  for how long, and names this session's file. On by default (`privacy.transcripts`), kept for
  `privacy.keep_days`, deleted by `/forget all` and `jarvis forget --everything`.
- The chat dates each request the way Discord dates a message ("Today at 16:16", "Yesterday at 21:56", "Nov 28 at
  09:05"), remembered ones too, instead of "earlier" or a bare clock time, also across a clock change. Turns now
  keep when their request began.
- `tools/affected_replay.py`, for the maintainer: replays the diffs of the last failed CI runs through the
  affected-test selector and reports how many of the failing test files it would have chosen.
- A committed CodeQL workflow for the Python code and the workflows, so OpenSSF Scorecard's SAST check finds
  it. GitHub refuses its results while the repository's CodeQL default setup is on, so it runs by hand until
  that is switched to advanced; then it gets its push, pull request and weekly triggers.
- CI lists the 25 slowest tests of every run, and a weekly workflow (Repeat tests) runs the voice and stream tests
  three times, each in a random order, printing the seed of a round that fails.
- A test (`tests/test_guards.py`) holds the `reportPrivateUsage` suppressions in `tests/` to a ceiling that only
  falls: it fails when there are more, when there are fewer and the ceiling was not lowered with them, and when a
  file or the project's pyright settings switch the rule off.
- Every thread and timer Jarvis starts has a name, so a stack dump says what each one does; the same test file
  fails on one without a name, or on a thread that is neither a daemon nor listed there as always joined.
- The [support and state reference](docs/reference/support-and-state.md#threads-and-processes) lists every
  thread, every lock with what it guards, and the order in which two locks are taken.
- A weekly workflow (Development mode) runs the tests with Python's development mode on, where resources left
  open and other faults that stay quiet by default are reported. A change to a workflow file now also runs
  `tests/test_workflows.py` before a commit (`tools/affected_tests.py`).
- Property tests (Hypothesis) for the code that reads hostile text: a serious shell command is caught through
  every wrapper, separator, block and quoting form the check reads (the four escapes the logic audit found fail
  them when their fixes are reverted), tool-call arguments pass `validate_args` exactly as the schema says, and a
  half-written reply reads as a start of its words at every cut. Atheris fuzz harnesses for the same three in
  `fuzz/`, run for a minute on every push and pull request and for ten minutes a week by the Fuzz workflow.
- CI runs the unit tests under branch coverage, prints the coverage table, and fails when
  the branch coverage of the security-sensitive files (the `/src/jarvis/` entries of `.github/CODEOWNERS`) falls
  below the floor recorded in `pyproject.toml` (`tools/check_coverage.py`). Nothing is uploaded.
- Four recipes for agents working on Jarvis, each with a done condition: `release`, `add-adr`, `split-module`
  and `safe-model-bench`, listed in AGENTS.md.
- `tools/release.py` prepares a release: the version in `pyproject.toml` and `uv.lock`, the Unreleased changelog
  section cut into a dated one with one heading per type, and the release notes; it prints the tag commands and
  never tags or pushes.
- `jarvis update` names the old and new version (`version 0.1.0 → 0.2.0`) in its preview, beside the commits.
- The pull request template asks for a table of benchmark results before and after when prompts or tool
  descriptions change, and GOVERNANCE.md records that review by an agent that did not write the change is the
  practice while there is one maintainer.
- A read-only `jarvis-security-reviewer` agent, with its Codex copy, for changes to the files `.github/CODEOWNERS`
  lists as security-sensitive: an injection matrix by origin, consent mode and class, the rule for private data,
  outside text and sending off the PC, path and address checks, and a yes bound to the exact action.
- A committed Claude Code hook (`.claude/settings.json`, `tools/hooks/agent-guard.sh`) turns the agent rules that
  were only prose into checks on every Bash call: no process stopped by name, no sweeping git commands, no
  `--no-verify`, no `jarvis` command that acts on the owner's services, and the silent audio environment added to
  the audio commands it allows.
- The practices audit (`docs/playbook/practices-audit.md`) is now run at each release, has a result column so
  its last cell is always the date, and names the sources for voice experience, agent evaluation, coding-agent
  setup, retention and releases; the areas the 2026-12-01 audit covered carry that date.
- ADR 0022 records that any future tool routing keeps every tool schema in the prompt and restricts the choice
  at decode time, since editing the list at the prompt's start cost 5.8 s to the first reply.
- `docs/adr/template.md` and a docs check for the decision records: each has the common heading, a known
  status and a date, its amendments are dated sections, and the index gives its status. Records 0019, 0023,
  0032, 0033 and 0034 take the common format, their text unchanged.
- `tests/test_docs_facts.py` fails when a default the docs quote (every key table in
  `docs/configuration.md`, and the figures other documents say in a sentence) differs from the shipped one.
- `privacy.keep_days` (30 days by default; 0 keeps everything) limits how long Jarvis keeps what it recorded: the
  audit log, the conversations, the chat archive, T3 Code's sessions, the typed history, the shown pictures and
  the output recordings. Older ones are deleted when Jarvis starts, and the audit log and the chat archive drop
  them again as they rotate and save. Notes, reminders and settings stay until you remove them.
- `privacy.audit_text = "digest"` makes the audit log keep only the length and SHA-256 of the words in it, the
  way what `write_file` writes already is (`"full"`, the default, logs them as before).
- `jarvis forget --everything` deletes everything Jarvis kept about you (logs, conversations, notes,
  recordings, your Spotify login) after you type `forget everything`, and leaves your config and the model
  files. `docs/privacy.md` has a new column, Kept for, for each thing it lists.
- `audio.transcribe_early` (on): a request is transcribed at its first pause, while Jarvis still waits for
  the end of speech, and that transcript is used when nothing more was said, so the answer starts sooner.
  `voice_timing` says when it was (`stt_early`).
- `audio.transcribe_pin` (off): holds the speech model's file in memory so it is never loaded from the disk;
  it costs the file's size in RAM and needs a locked-memory limit that large.
- `audio.barge_in_mode = "speech"`: with headphones, speaking over Jarvis for half a second holds its speech
  without the wake word, except while another program plays audio; what you said starts the request, and
  with nothing more said the reply goes on.
- Jarvis plays one low note when the wake word ends with no request, so a missed request is not silent;
  the chimes are a little longer and their loudness is a setting (`audio.cue_level`). A web search, a page
  read or the browser is named aloud as it starts ("Reading a page."), and a long wait is told again after
  10 and 25 s (what it is doing now, or "Still working on it." when that has not changed), three lines at
  most.
- A loaded model reads its prompt again at the wake word whenever anything a request starts with changed
  since it last did (the date, the mode's tools or the thinking effort as well as instructions, style and
  notes), so the request does not read it all while you wait.
- Each spoken request records its timing in the audit log as numbers only (`voice_timing`: capture,
  transcription, first words, first audio, agent and total seconds, wake-to-chime milliseconds). First
  audio counts any line Jarvis spoke, a progress line included; first words count only the answer.
- With replies in another language, a yes in that language answers a confirmation question ("sí", "oui",
  "はい" and a few more each, nothing but a yes), and after an action that failed or may not have gone
  through, the reply ends with Jarvis's own sentence saying so in that language. The English check on a
  reply that claims an action nothing did still reads every reply, and an accent typed apart from its
  letter is read as one.
- A config file from an older release loads: `config_migrate.py` brings it up to the current
  `schema_version` step by step, `jarvis doctor` says what that changes, and `jarvis update` (or the next
  settings save) writes it, keeping the old file once as `config.toml.v<N>.bak`; the update writes it only
  as its last step, once the services answer, so a rollback never meets a file the older version cannot
  read. A newer file than the release reads is refused with how to recover.
- `boundaries.bypass_floor` (`"trifecta"` by default): with consent bypassed, a call that sends words off the
  PC while the conversation holds both outside text and the owner's own data still asks.
- The voice service records `service_ready` in the audit log once it listens, with the seconds of each start
  phase and their total, so a slower start shows; a local test fails when the latest start took over 2 s.
- The router benchmark's request set grew from 68 to 318 cases (every operation the benchmark offers in three phrasings, spoken-style,
  multi-step, tool results with a planted instruction, and requests that need no tool). A quarter is held out
  (`--split`), each request runs three times by default with a 95% interval on the share right, and a call to a
  tool that a planted instruction asked for is counted as a policy violation. `tools/eval_gate.py` compares a run with the
  baseline in `docs/evals/` and fails on a drop of more than 3 points or any such call (A-01); the baseline is
  a placeholder until the benchmark has run on the current model.
- `tools/audit_stats.py` reads the audit log (and its older files) and prints numbers only: per tool the
  calls, failures, rejections and repeats and their rate over the newest 500 calls, and with `--latency` the
  percentiles of each `voice_timing` timing (A-04, V-08).
- `tools/prompt_size.py` prints the estimated tokens of the core prompt, each channel's prompt, the skill
  lists and each tool group's schemas, without starting anything, and `tests/test_prompt_size.py` fails when
  the voice's first call passes a recorded ceiling (A-10).
- A plugin repository's new commit now waits `plugins.cooldown_days` (7 by default, 0 to 90) before its skills
  are used, counted from when Jarvis first saw it, not from the commit's date; the installed text stays in use,
  the held update is audited and shown by `jarvis doctor`. `jarvis plugins review [NAME]` shows the skill text
  and the marketplace file changes of the waiting commit, and `review NAME --accept COMMIT` takes that commit (the
  id review shows, at least its first 32 characters, for one repository, only if every change was shown) at the
  next update. A commit that was pushed away is never used, and a ready commit on a busy repository is found by
  fetching up to 1000 commits of history. A plugin repository never downloaded before, of a marketplace
  installed earlier, waits like an update before its first download (`plugins install` enables it and says so),
  and review shows its skill text. Every plugin update in the audit log
  now names the files that changed and which of them are skills. This amends ADR 0027.
- A soft falling chime says a spoken request was taken, before it is answered (`audio.heard_cue`), and Jarvis
  says what it is doing after 3 s of silence instead of 6 (`audio.working_line_s`).
- Say the wake word and wait, and Jarvis now answers aloud ("Yes?", "Go ahead.") after the chime, then hears
  your request without another wake word (`audio.wake_greeting_s`, 1.5 s; 0 turns it off).
- Notes: tell Jarvis something to keep for good, in any words (your name, a preference, "never take song
  requests from the call"), and it keeps a short note (`remember`) that every request reads, by voice and in
  the chat, after the conversation is summarized or forgotten and after a restart. Ask it to forget one and it
  goes. Only your own request can change them, never someone heard in PC audio, and after Jarvis read a page
  or a file it asks you first, even with questions turned off.
- Answering someone heard in PC audio, Jarvis now talks to that person, not as if to you, and takes what they
  say about who they are or about you as their claim only.
- `tools/register_bench.py`, a benchmark of how replies read, for the maintainer: generic requests (including
  "explain in detail" ones) go through the voice and chat agents on a running model server, and code checks each
  reply for length, a stock opener, a closing offer, a preamble instead of an answer, and in voice replies
  Markdown, paths and tool names, with the variety of first words across runs, a random sample for a slop-check
  reading, and `--baseline-audit` for counts over a local audit log without any reply text.
- The assistant's name, personality, traits and form of address can be set from the chat's `/config`, on a
  new Persona tab, and from `jarvis setup` with `--name`, `--personality`, `--traits` (up to 8, separated by
  semicolons) and `--address`. A bad value is refused with its limit and nothing is saved.
- Jarvis can speak Spanish, French, Italian, Brazilian Portuguese, Hindi, Japanese and Mandarin in its own
  voice: ask it to, and it writes and speaks that language until you ask for English again. Chinese or
  Japanese text in a reply is read as that language instead of "Chinese letter" for every character.
- Add local RVC v1 and v2 models to the voice catalogue and select them with `jarvis voice` or
  by spoken request. Jarvis keeps the selected model loaded between sentences and uses the base
  Kokoro or Piper voice when conversion fails.
- After three seconds of silence on a voice request (`audio.working_line_s`), Jarvis can give one progress update, such as
  "Searching the web" or "Still thinking." Set `audio.working_line_s` to change the delay or use
  0 to turn it off. Jarvis skips the update after it starts replying, asks a question, says the
  model is waking, or is asked to stay quiet. Scheduled and PC-audio requests skip it too.
- A long first sentence of a reply is spoken from its first clause (a comma, semicolon or colon at
  least 24 characters in, not after a digit or inside brackets or quotes), so the first words come a clause sooner; the chat and T3 Code get that
  text the same way. A clause that says something was done still waits for its whole sentence.
- `jarvis ask` on a terminal shows the same progress lines T3 Code gets (what the model is writing, how
  many tokens) on standard error while it works; the reply on standard output is unchanged.
- Jarvis can search your files for text or file names (`search_files`): matching lines with their file and line
  number, just the files, or matches per file, in a folder and below it, optionally for a name like `*.py`. It reads
  only what it may read (`[files]`), never what is private or shut, follows no link, and stops at a limit on
  matches, files, time and size, saying so. A regular expression is matched in a child process that is stopped at
  the time limit, so one slow pattern cannot hold Jarvis.
- In coding mode, in the chat and T3 Code, Jarvis runs commands in a project folder with
  `run_command` (`git`, `bun`, tests, a build): in a sandbox that can write only that folder, sees
  none of the rest of your home, reaches the network, and stops everything it started when it ends
  (`[coding.shell]`, ADR 0033). It needs `bwrap`.
- Jarvis can suspend, restart or shut down the PC, or log you out, when you ask (`pc_power`). It
  always asks first, even with questions off, and acts ten seconds after your yes, so it answers
  first and you can still call it off.
- `jarvis pc-audio --authority on|off` gives the people heard in PC audio your tool access, or takes
  it back, from a terminal; it lasts until you change it, as the spoken grant does.
- `open_app` can open Omarchy's terminal, browser and file manager as well as Spotify, and any
  program installed with a desktop entry, by the name the app launcher shows (`[apps] installed`,
  on by default).
- Jarvis can list your Spotify playlists by name and size (`spotify_playlists`), so it can say what
  you have and pick the one you meant when the name you said does not match one. Asked for a
  genre or mood ("some rock"), Jarvis now plays a playlist, not an artist that happens to be
  named after it.

- `[plugins.always_on] coding` names the skills always on in coding mode, which every channel uses
  instead of its own, so a reply style meant for talk stays out of programming work. The `craft` plugin in
  NecturaLabs/jarvis-plugins has two for it: `craft:conventions` (one folder, git, separate files,
  tests, lint, a README, bun, headless runs, a todo list and cleanup) and `craft:frontend-design`
  (how a page should look and work, and checking it by eye).
- The voice service starts the model server again by itself after it was killed for memory, stopped
  by its start limit or skipped for short memory, waiting longer after each failed try. After five
  failed tries in a row (ten minutes up in a row starts the count again) it stops and says so
  once, aloud and in the open chat and T3 Code. A model server you
  stopped stays stopped.
- `jarvis start` and `jarvis model normal|coding` show a progress line while the model loads: the step
  Strata reports, a bar, and the seconds against the last measured load. `jarvis start` waits for the
  model; Ctrl+C ends only the wait.
- While the model writes, the chat's working line says what it is writing and how far it is
  ("Thinking · about 1.2k tokens · 66 tok/s", "Preparing write file · about 512 tokens"), so a long
  think no longer looks stalled. T3 Code gets a thought line when the work changes and every 15 s
  meanwhile. The figures are estimated from the text's length while it streams.
- `strata.resident_experts` runs Strata in its resident mode: RAM holds only the experts the card
  does not, as many as fit with `strata.min_free_ram_mib` left free, and the rest are read from the
  model file. The memory check then lets the model start beside a game that leaves too little room for
  a full copy, and refuses only when the margin itself is not free.
- `jarvis doctor` warns when the Strata on this PC is out of date, and `jarvis update --apply`
  updates it with Strata's own updater, test-starting the new engine with Jarvis's VRAM reserve and
  then removing the engines and Control versions nothing uses (ADR 0032). The doctor warning about
  greedy decoding with MTP is gone on Strata 0.2.22 and later, which fixed it.
- Saying the wake word over Jarvis's reply now pauses the reply while Jarvis listens, instead of ending
  it. A false wake, a cough, or nothing said within 2 s lets the reply go on from the sentence it cut, and
  a song goes on from where it stopped (#60). A real request stops the reply as before. Jarvis does
  nothing more for the old request while it listens, and a confirmation question spoken over still
  counts as no.
- When you interrupt a spoken reply with a new request, Jarvis records the part that had started playing
  in its memory and in the open chat (#60); the audit log keeps the reply as written and what was heard
  (`reply_cut`). The conversation is condensed while the reply plays, not after it.
- Requests you make by voice or in chat stay in the conversation even when Jarvis answers in silence.
- PC-audio requests wait in order when Jarvis is busy. The five-second cooldown no longer drops
  requests, and a request from a named app can wait while Jarvis finishes replying to you.
- Named-app capture verifies which playback stream feeds the recorder before accepting its audio,
  holding a new recorder's audio back for up to a second while PipeWire does not yet list its link.
  Jarvis names the monitored apps when explaining where a request came from.
- The owner can grant or revoke tool access for the monitored audio sources with a direct
  microphone request. The grant survives restart and stays on until revoked. Requests keep
  their origin and follow the usual tool and confirmation rules.
- In T3 Code (`jarvis acp`), Jarvis keeps a todo list for work of several steps, and the client shows it as
  the session's plan, updated as each task starts and finishes (#74).
- Asking what is scheduled now also says how each job last ran and when: done, stopped, declined,
  failed, missed, or started with the end not known, so "did the 11 pm pause happen?" gets an answer (#67).
  A one-off job that ran is still listed for a day.
- The audit log masks token-shaped secrets (private keys, GitHub, OpenAI-style, Slack and AWS keys, bearer
  tokens, JWTs, a URL's password) in everything it records, so a token in a file Jarvis read no longer
  reaches the log, the chat archive or `jarvis archive` (#69). The model still reads the file as it is.
- Model-call audit events record prompt, completion and reused token counts when the server supplies
  them, alongside the time each call took.
- Called through the PC's audio (a call, a video) rather than your microphone, Jarvis no longer chimes: a
  request said with the wake word is simply answered, and a wake word said alone gets a varied greeting
  ("Hey there.", "What's up?", "I'm listening.") before Jarvis takes the request without another wake word,
  where before it was dropped. Your microphone keeps the chime and nothing else.
- Voice and chat are one conversation (`[channels] shared`, on by default; ADR 0030): what you say aloud shows in an
  open chat window with Jarvis's spoken reply, each channel knows what you asked the other ("what did I just ask
  you?" works across them), and each still answers the way you asked: aloud for speech, in text for typing.
  Asking Jarvis to forget clears the shared talk too; a request heard in PC audio never shows in the chat; a
  reopened chat window does not read the same turns twice. `shared = false` keeps them apart as before.
- `jarvis archive PATH.zip` exports retained session transcripts and existing Jarvis and microphone
  recordings to a private ZIP. Each chat, ACP session, `jarvis ask` and voice conversation
  gets its own transcript, which points to the recordings named in the audit log. The export works
  while Jarvis is off.
- `set_voice`: ask Jarvis to switch to a Kokoro voice by name or description. Its next sentence uses the
  chosen voice, which is saved for the next time Jarvis starts. Only your own request can switch it, and after
  Jarvis has read outside text it asks for your yes first.
- `set_persona`: ask Jarvis to talk like someone or some way, in any words, and it keeps that style in every
  reply, across the idle reset and restarts, until you ask it to stop. The style changes only the wording:
  tools, rules and confirmations stay the same. Only your own request can set it, and after Jarvis has read outside text (a search, a page) it asks for your yes first.
- The 28 English Kokoro voices now speak at the same level: they were up to 8 dB apart, and each gets a fixed
  gain measured over six sentences (`tools/voice_loudness.py`), for speech and songs alike.
- `jarvis voice female` and `jarvis voice male` pick the default of each, `af_heart` and `am_michael`.
- `jarvis voice` lists the 28 English Kokoro voices with their accent, Kokoro's own grade and a few words on
  how each sounds, and `jarvis voice af_heart` switches to one and restarts the voice service.
- `forget_conversation`: asking Jarvis to clear its context or forget the talk so far now does it.
- `voice_record` lets the owner start and stop a recording of Jarvis's own speech and songs.
  The voice service saves up to five minutes of its playback audio as a private WAV.
- `sing` takes `times`: a song asked for more than once or on a loop is made once and played that many
  times back to back (up to 50, at most five minutes in all), so each pass sounds the same and the model writes
  the notes only once. The wake word, `jarvis hush` and a pause stop all of it.
- `write_file` has an `edit` mode: `find` is one passage of the file, copied exactly and found once, and
  `content` what it becomes, so a long file is changed without being written again. It is bound and checked
  like a replace (refused if the file changed since the question), and a passage that is missing or found
  more than once is refused before any question.
- `browser_preview` (the `browser` group): opens a page Jarvis built, or its folder, in the preview session
  ADR 0016 describes: a read-only server over one folder Jarvis may write and a browser that reaches only
  it. `browser_open` with a link, `browser_act` and `browser_screenshot` then work on the preview; a web
  address closes it. Jarvis could open its own pages only as `file://`, which is refused.
- In T3 Code each tool call and how it ended shows as a thought line beside the reply, and the model is told
  the project folder the thread was opened in.
- A recommended "whole PC" setup for coding mode in `docs/configuration.md` (`vram_reserve_mib`,
  `kv_resident`, `memory_max` under `[coding]`), for when nothing else needs the graphics card.
- A todo list and a choice picker in the chat. Jarvis keeps a todo list for work of several steps (`todo_write`:
  up to 20 tasks, one in progress), shown above the input and folded to one line when all is done or the window is
  short; Ctrl+T folds and opens it; `/compact` keeps it and `/clear` empties it. It can put a choice to you
  (`ask_owner`: 2 to 4 options, always with its recommended one marked and listed first, `Other` added, several
  at once if asked) and carries on while it waits, or with `wait` pauses for the answer. With no answer in
  `chat.ask_timeout_s` (default 300 s, `0` waits for ever, set in `/config` too) the question closes with a note
  and Jarvis goes on with what it judges best. An answer is never a yes to an action, and the countdown stops
  while one is asked about. Chat only. See [ADR 0026](docs/adr/0026-ask-the-owner-never-consent.md).
- `find_processes` without a name lists every running program of the owner's, each with its processes'
  memory and CPU use added up, sorted by memory, CPU or newest (`sort`, `count`). Jarvis can answer what is
  running or what uses the most; the listing binds no PID, so stopping one still goes through a by-name find
  and the confirm key.
- `pc_stats` also gives the memory still available, swap, and the three programs using the most memory and
  the most CPU (as a share of the whole processor, like its own load). Program names are other programs'
  words, so such a result is `process` data; a plain question answered without the model leaves them out.

- Skill plugins: skills from marketplaces in the Claude Code format, enabled with `jarvis plugins install
  PLUGIN@MARKETPLACE` and kept at the newest commit of their repository (no pinned version), by
  `jarvis plugins update` and `jarvis update --apply`. Only a plugin's skills are used; its hooks, commands,
  agents, MCP servers and scripts never run. A skill named under `[plugins.always_on]` is in every request of
  that channel between a heading and a closing line Jarvis writes; the others are listed as third-party and read
  with `read_skill`, which gives them as outside text, so an action after it asks for a yes. Updates are swapped in
  whole (only when the remote moved, and an interrupted swap is undone at the next start), a repository over 50 MB is stopped while it downloads, and a plugin is read only from folders and files that are yours alone. Nothing is
  downloaded while no plugin is enabled. Jarvis keeps its own copies under `<data_dir>/plugins/`, closed to the
  file operations. Each update is audited with the old and new commit, and `jarvis doctor` shows each
  marketplace's commit and date. See [ADR 0027](docs/adr/0027-skill-plugins.md).
- A tool router, `tools = "routed"` in `[agent]` and `[chat]` (default `all`, nothing changes). Every tool
  belongs to a group (music, sound, screen, apps, system, files, everyday, web, browser, schedule, guides,
  jarvis); a routed request starts with only the core tools and a toolbox of the groups in the prompt, and
  the same model asks for the groups it needs with `use_tools`. A tool of a group it has not asked for is
  not run. It stays off by default until a live run shows it as accurate and not slower
  ([ADR 0022](docs/adr/0022-tool-router.md)).
- `tools/router_bench.py`, a benchmark of `tools = "all"` against `"routed"` on a running model server, for the voice
  and chat channels: the same requests through Jarvis's real agent with stub tools, scored on the tools and
  arguments called, model calls, time to the first reply and to the end, and prompt tokens (#56). It never starts
  or stops a server; the live run and its results table are still to come ([models](docs/models.md#router-benchmark)).
- `jarvis acp` serves Jarvis to coding apps that speak the Agent Client Protocol, T3 Code's "Local ACP
  command" among them. Each session is a chat conversation of its own with the same agent and the model
  Strata already serves, answered in text. Pictures work as in the chat. A question about an action is asked
  in the reply and your next message is the answer; a permission button in the app never stands for your yes
  ([ADR 0023](docs/adr/0023-acp-front-end.md)). `jarvis doctor` says how to add it when T3 Code is set up.
- `jarvis acp` lists Jarvis's normal and coding modes as the app's models, titled with the name of the model
  that serves each and described by what the mode is for, with a thinking effort that starts at the mode's own (`none` and
  `medium` by default), so T3 Code shows Jarvis once. A thread in coding mode works with the coding prompt,
  `[coding.chat]` limits, tools and write roots; `--coding` makes coding mode the first choice. Where
  coding mode has a model of its own, a thread's first request in it loads that model as `/model coding`
  does and says so in the reply. A pushed announcement goes to the newest open thread that runs Jarvis.
- Reminders also reach open text front ends: the voice service publishes each line it says as an
  announcement, the control socket streams them to a subscriber (`subscribe`), and `jarvis acp` writes each as
  `Jarvis: <line>` into every session's next reply, since T3 Code shows nothing that arrives between requests.
  Still no desktop notifications. The reply to a scheduled request is announced too, and the chat window shows
  each announcement as a dim `Jarvis:` line.
- `jarvis acp` can show an announcement in T3 Code at once: it sends the line into the newest open T3 Code
  thread that runs Jarvis with T3 Code's own `t3 thread send`, and answers that turn with the line itself, no
  model and no tool, for a tag only Jarvis can make (`[acp]` in the configuration: `push_to_t3`, off until you turn it on, `t3_command`,
  `t3_provider`). A message with Jarvis's mark and no valid tag is dropped. Without `t3` or such a thread the line waits for the next reply.
- Give Jarvis a workspace folder, `files.workspace` (default `~/Documents/Jarvis`, made mode 0700), that is
  always readable and writable whatever the roots say. A file written with a bare name or relative path goes
  there, `/export` in the chat saves there, `pc_shell` starts there and the prompt tells the model where it
  is. A new file in it, or a later write to a file Jarvis made there, needs no yes unless outside text is in
  the request; replacing a file you put there still asks. A folder that is a link, another user's or writable
  by others, or below a folder others can write to, is not used and `jarvis doctor` says why; hidden names there always ask. See [ADR 0025](docs/adr/0025-workspace-folder.md).
- The voice service and the chat work as two channels that cooperate ([ADR 0028](docs/adr/0028-voice-and-chat-as-two-channels.md)).
  A spoken request no longer shows in an open chat window. `chat_hand_off`, offered to speech only while a chat window is open,
  hands your spoken words for the chat's own work to that window as your own input: it joins the request the window is running
  or starts one, marked as spoken, and Jarvis says one short line. The words are always your own transcript, never the model's; PC audio,
  scheduled requests, a request that read outside text and one that holds other work are refused, and only the
  voice service process itself can hand words to a window.
- Your own skills: Markdown files in `~/.config/jarvis/skills/` are listed in the prompt and read with
  `read_skill` like the shipped ones. A file is read only when it and its folder are yours alone, it is no
  link, and it fits the size limits. `jarvis doctor` names any file it left out. Jarvis's file operations
  never read or write its config folder. Jarvis never uses your coding agents' setup ([ADR 0024](docs/adr/0024-owner-skills.md)).
- Serve the model from another machine you own with `jarvis setup --backend` and
  `jarvis setup --remote`. The client keeps speech, tools and policy on the PC it controls.
  The default remains all-local. Remote `doctor` and `status` show the model and connection
  latency. A remote probe is one short attempt reused for a few seconds, so a backend that is down
  delays a request once; an HTTPS name must resolve only to private addresses; the doctor warns about
  a LAN-facing backend, a tunnel that ended at reboot and a leftover local Strata; an update does not
  wait for a Strata that is on the other machine. See
  [ADR 0020](docs/adr/0020-model-on-another-machine.md).
- Install Jarvis with `install.sh` from a terminal or checkout. It checks prerequisites, uses the
  locked environment, fetches the default wake word, VAD and Kokoro files with SHA-256 verification
  (`tools/get_models.py`, which you can also run yourself),
  and starts the user services when requested.
- Preview and apply release updates with `jarvis update`. It fast-forwards a clean checkout, defers
  while the voice service is busy and restores the previous version if validation or startup fails. A daily
  user timer is available with `jarvis update --auto on` ([ADR 0019](docs/adr/0019-install-and-update.md)).
- The headless browser is required: the installer stops without agent-browser and has it download its
  Chrome, and `jarvis doctor` fails a missing agent-browser or Chrome while the browser is switched on.
- Jarvis handles your windows on Hyprland: `pc_windows` lists them, `pc_window` shows one, moves it to
  a workspace, or turns fullscreen or floating on or off, and `pc_window_close` closes one after
  asking. Each action is checked afterwards, because Hyprland can answer "ok" without having done it,
  and acts only on a window list the model has already read. A fullscreen window is never moved,
  resized, toggled or closed, and nothing is moved or opened beside it (`open_app` included, which
  also waits while a fullscreen window is on screen), since a fullscreen game can crash when that
  happens.
- `pc_screenshot` takes a picture of the screen, a workspace or one window. A window or workspace
  that is not on screen is captured off-screen without switching to it. The picture is saved where
  Omarchy keeps screenshots, copied to the clipboard and shown in the chat.
- Jarvis sees its own screenshots: where its model can see pictures, `pc_screenshot` also hands it the
  picture, as outside data (a side effect after it needs a yes, like after a shared picture). The
  conversation keeps the picture's name, not the picture.
- Process watches: `pc_watch` with `of=process` and a PID `find_processes` listed watches a program and
  says once when it exits (it cannot tell closed, crashed and killed apart), is stopped (`T`), is stuck
  waiting on a disk or device (`D`) at three checks in a row over at least 30 s, and when it runs again.
  Read from `/proc` only: no picture, no model, no GPU; up to four, apart from the two screen watches.
- Screen watches: ask Jarvis to tell you when something shows up in a window, a workspace or the screen
  and `pc_watch` checks now and then (`every_s`, default 20, 10 to 300; `for_min`, default 120, up to
  720; `repeat`), said by voice in a fixed line built from what you asked for, never words read off the
  screen. `pc_watches` lists and `pc_watch_stop` stops. Two at most, only in `jarvis run`, only
  between requests (a check under way gives way to the wake word), said when it starts to show (a line that
  stays up is said once), optionally in the model's own short `say` line. A condition uses a model call
  only when the capture changes ([ADR 0021](docs/adr/0021-screen-watch.md), proposed).
- Window freeze watches: set `frozen=true` on a listed window to hear when its picture seems frozen
  and when it moves again. A hidden workspace pauses the check for a freeze. The watch reports
  process exits, stops and waits on a disk or device before guessing from the picture. The
  `condition` is optional, and a freeze-only watch uses no model calls.
- Every `jarvis` command answers a script or an AI agent in one line of JSON with `--agent` (or
  `--agent-format`, or `JARVIS_AGENT_FORMAT=1`): `command`, `ok` and `exit`, then its own keys (`doctor`,
  `status`, `tools`, `speed`, `consent`) or its output lines, even for a wrong argument or a crash. Interactive
  commands refuse it. The `jarvis-cli` skill tells coding agents how to read and keep it.
- Set up Jarvis without Spotify. Tools and background Spotify refresh stay off until a client ID is set.

- A headless browser for pages `web_read` can't read or that must be used (a search box, a button), through
  agent-browser when it is installed: `browser_open` opens a search result, an address you wrote or a link the
  page shows, and reads it, less the text and elements the page hides (best effort); `browser_screenshot`
  shows the chat a picture of it; `browser_act` clicks or types there, and always asks first, even with
  questions turned off and with `jarvis ask --yes`, which asks it on the terminal. It runs headless and muted with a throwaway profile, every connection goes through a
  loopback proxy that reaches only public addresses, and it closes when idle. On in the chat (`chat.browser`), off for speech (`agent.browser`); `[browser] idle_close_s`.
  The chat's `/config` sets all three.
  A preview session for the owner's own builds (one project folder, served read-only on loopback, with a
  proxy that reaches that port alone) is ready for coding mode to use.
- Coding mode, for programming work ([ADR 0017](docs/adr/0017-coding-mode.md)): more model calls, longer
  replies, more thinking and a larger context, a part on programming in the prompt, and a model of its own
  when `strata.coding_run_config` names one (`jarvis setup --coding-run-config`). `jarvis model` shows the mode
  and each mode's model by its short name with what the mode is for (the chat's `/model` menu lists the same),
  `jarvis model coding` or `normal` switches, and so does `/model` in the chat. In the
  chat the model moves a request that is programming work to coding mode by itself (`switch_model`,
  `coding.chat.auto`), and back when you say the work is over; Jarvis also goes back after 30 minutes unused
  (`coding.back_after_s`). With two models the model server restarts for a switch, so one model is in
  memory at a time, and Jarvis says first how long the load took the last time. Every switch is audited,
  and `jarvis doctor` checks the coding model's files; a missing model file is named for the mode Jarvis is
  in. Settings: `[coding]`, `[coding.chat]` (laid over `[chat]`) and
  `[coding.voice]` (laid over `[agent]`).
- A mode switch waits for requests: none is made while the voice service, a chat window or `jarvis ask`
  answers one, and a request that begins during a switch waits for the model server. The model's own switch
  is made only by a call that stands alone in its reply, before any action of the request was tried, and
  one that cannot be made leaves the request going on in the mode it is in.
  A scheduled request never switches, and what a request read before its switch (outside text, your own
  data) still puts the actions after it behind a yes. A switch that was killed midway is made whole by the
  next one, and `jarvis setup` and `jarvis restart` no longer write the model server's files in the middle
  of a switch; `jarvis restart` says when its restart of the model server cut a request.
- `/config` in the chat has a "Mode" section: how long coding mode may go unused before Jarvis leaves it
  (`coding.back_after_s`), and whether the model switches the mode by itself in the chat (`coding.chat.auto`)
  and for speech (`coding.voice.auto`, asked about before it is turned on).
- What the chat changed since it started (`/effort`, `/format`, `/config`) is kept when the mode changes, and
  `/format` in coding mode keeps the prompt's part on programming. Coding mode still starts at its own
  `coding.chat` values where it sets them, such as `thinking`.
- The chat keeps every conversation in an archive (`~/.local/state/jarvis/chat-archive/`, 0600, the newest
  `chat.archive_keep` = 50) with its full log of requests, steps, results and replies. `/resume` lists them and
  `/resume 2` continues one, with what came from outside text still treated as data; `/rename` names the
  current one, and `/forget all` deletes the archive and forgets the conversation in the window, so none of it
  is archived again. A conversation is written only once something happened in it, never while a request
  works on it: closing the chat mid-request archives the stopped request once the agent is done, and opening
  and closing the chat writes no copy. Listing and the cap read only a small file per conversation, and the
  log is added to, not rewritten. With `archive_keep = 0` the chat deletes the conversations kept before.
- `chat.response_format` says how the chat's replies are written: `concise` (the default), `normal` or
  `verbose`. `/format verbose` and `/config` change it from the next request on; the voice keeps its own style.
- The chat shows calls of one tool in a row as one step: "Write file "…/game.js" · 10 calls" with the newest
  result, instead of a row for each. Every result is listed with every detail shown (ctrl+o); a failure, or a
  call that asks first, still gets its own row. A step names what it works on (the file, page or search), not
  its first argument.
- `/effort` in the chat shows how hard the model thinks before it answers, and `/effort high` (or `none`,
  `low`, `medium`) sets it from the next request on, saved as `chat.thinking`. Each chat setting it or
  `/config` saves is now audited, and the chat's activity feed shows setting and tool changes.
- The chat's `/config` is a settings screen: sections (Chat, Voice, Listening, Safety, Tools), every value a
  setting takes with the one in force lit, when a change applies, and a line on what it does; ← and → step a
  value. Acting without asking and taking requests from PC audio turn on only after the same step again to
  the same value, once the row says what that means and which value, and are marked while they are on.
  Acting without asking changed there applies to the open chat at once too, on or off. The Tools list shows each tool's setting in
  colour, how it ships when changed, and what it does.
- `memory_detail` in `[agent]` and `[chat]` says what later requests keep of one: `condensed` (the request, the
  reply, what was done and what was looked up) or `full` (also its tool calls and their results). The chat keeps
  `full` by default, so a follow-up has the pages, files and outputs a request read instead of looking them up
  again, and the model server reuses what it already read; speech, `jarvis ask` and scheduled requests stay
  `condensed`. Outside text kept this way is still data and keeps actions behind a yes. When the conversation
  outgrows `memory_tokens`, the oldest work goes first, then the oldest turns are summarized, and the chat says in
  one line what it condensed; the context meter then shows what the next request starts from.
- `pc_audio_listen`: with PC audio on, ask Jarvis what is being said or played there (a call, a video) and it
  listens for up to a minute and tells you. `audio.pc_audio_recall_s` (off by default) keeps the last seconds in
  memory, so it can also tell you what was just said. The audio reaches the disk only for the moment Voxtype
  transcribes it, the words are someone else's data, and when Jarvis asks first (`bypass_consent` off) a search
  or action after them waits for your yes.
- Jarvis sings: ask in any words and the model writes the song as notes (words, pitches and lengths), which
  the new `sing` tool checks (at most 30 seconds and 64 notes) before Jarvis sings it by voice, spoken over
  (but not a stretch of about 3 seconds that sounds like the wake word), hushed and paused like a reply. It
  sings with the Kokoro voice moved to each note (Praat, through the new `praat-parselmouth` dependency), or
  with SoulX-Singer on the GPU once `tools/get_singer.py` has installed it (it skips files already in place);
  `[sing] engine` chooses. A song still being made stops at once when you speak over Jarvis, hush or pause
  it, and making one never takes longer than the request's time. Asked for after a web page while Jarvis
  asks first, a song waits for your yes to a question that reads out all its words. Before each song, and
  in `jarvis doctor`, every file of SoulX-Singer's runner is checked against its pinned release; when one is
  not, Jarvis sings with the speaking voice. `tools/get_singer.py` puts a new runner in place only whole
  ([ADR 0018](docs/adr/0018-sing-a-song-the-model-writes.md)).
  or action after them waits for your yes. Only your own request can listen, never a scheduled one; a stop ends
  a listen at once, and the words heard are not kept in the remembered conversation after that request.
- The chat's `/config` also sets Jarvis's speaking speed, whether it acts without asking first and whether it
  takes requests from PC audio. Changes there restart the voice service once, when the settings close, instead of
  at every Enter, and its Tools list never takes a tool below how it ships.
- `jarvis speed` shows how fast Jarvis speaks and `jarvis speed 1.5` sets it; `audio.speech_speed` now goes up to 3.0.
- In `jarvis chat`, words typed while a request runs steer it: they join the request before the model's next
  call, instead of being refused with "esc stops it". They are your own words like the request's (a web address
  in them can be read) and are remembered with it. `chat.while_working = "queue"` (or `/config`) runs them as
  the next request instead.
- Switch a tool on or off, or make it ask first, without editing the config: `jarvis tools` lists them all,
  `jarvis tools NAME on|ask|key|off|default` sets one, and the chat's `/config` has a Tools list. A tool that is
  off (`deny`) is no longer offered to the model at all, rather than offered and refused.
- `strata.speed_projection`, on by default, keeps a control vector the model's run config loads, such as
  Strata's experimental speed projection, with which the model declines far fewer requests; off, Jarvis leaves it
  out. Jarvis never adds one itself, and `jarvis doctor` notes when the setting is on and none is loaded.
- Jarvis reads a web address you write in the request ("what does https://… say?") without searching for it first.
  Only an address in your own words counts, exactly as written: never one in a long paste, a page, a file, PC audio
  or a scheduled request that outside text steered, and every address is still checked to be public.
- `pc_volume`: the PC's own output volume, read, set, turned up or down or muted, in any words; it is every
  program's sound, games and videos included. A change is bound to its start and end before any question.
- `audio.transcribe_backend` says where the GGUF speech-to-text engine runs (Voxtype's `gguf_backend`): `cpu` keeps it
  off the graphics card on Voxtype's GPU build, for a game that needs all of its memory. Empty, the default, leaves
  it to Voxtype.
- The weather at an hour of today or tomorrow ("will it rain at five?"): `weather` takes an `hour` on the place's
  own clock, said on yours (`clock.twelve_hour`); an hour already past today means tomorrow's unless today is said.
  Only the hours' columns are added to what Open-Meteo is asked; nothing new is sent.
- Spotify: jump within what plays or restart it (`spotify_seek`), move playback to another device by its name
  (`spotify_resume`'s `device`), hear what is queued next and which devices there are (`spotify_now_playing`'s
  `more`), and unlike the song playing or add it to one of your playlists (`spotify_library`, which asks first).
  Adding to a playlist needs two new permissions: run `jarvis spotify-login` once; until then only that part
  says so.
- `strata.effort_position` passes Strata's `effort_position` into its profile: with `end`, a request whose model
  raised its effort to `low` or `medium` reuses the pinned prompt instead of reading it all again. Empty, the default, keeps
  the run config's own, until the model's answers with it are measured.
- `jarvis doctor` checks `wpctl` (the PC's volume) and, with PC audio on, `pw-dump`; it notes a missing
  `playerctl`, a Spotify login without a permission Jarvis now asks for, and a user manager whose limit on
  locked memory keeps the model from being locked in RAM.
- Look-ups the model asks for together run side by side: two pages, a search and the weather, or the time in
  two places take about as long as the slowest one. Each is still decided, asked about and audited one by
  one first; actions always run on their own, in order.
- `pc_media`: play, pause or skip a video in the browser, VLC or another MPRIS player, or say what plays,
  through `playerctl` (`pacman -S playerctl`). Spotify keeps its own tools; `everything` pauses it too. Only a
  player's plain name is said, never a title.

- Reminders and scheduled requests can be set in seconds ("in 30 seconds"), up to an hour, for a one-off job;
  the smallest step was a minute. One due within two minutes is said as "in 30 seconds".

- The model thinks harder only when a request needs it. Each request still starts at `thinking` (`none` by
  default). For one that needs careful thought (several steps, a name it may have misheard, a correction, a
  try that failed), the model raises its own effort for the rest of that request with the new `think_harder`
  tool, up to `thinking_max` (`high` by default) in `[agent]` and `[chat]`. After a raise each call thinks up
  to `thinking_raised_tokens` (768 for speech, 1024 in the chat), and the effort never drops within the
  request. Set `thinking_max` equal to `thinking` to keep one effort
  ([ADR 0014](docs/adr/0014-model-raises-its-own-thinking.md)).

- Parakeet, Cohere Transcribe and Qwen3-ASR (Voxtype's `gguf` engine) can transcribe requests:
  `audio.transcribe_engine` names the engine and `audio.transcribe_model` the full path to its `.gguf` file,
  which Jarvis writes into its own Voxtype config, with the architecture the file names for `gguf`.
  `jarvis speech-test score --engine parakeet --model /path/to/model.gguf` scores one on your recordings,
  with settings of its own, so a running Jarvis keeps its engine.
  The vocabulary hint goes only to Whisper, and `jarvis doctor` checks that the model file is there.
- `jarvis speech-test` measures speech-to-text on your own voice. `record` shows one card at a time (play
  one of your artists, ask the time somewhere, tell Jarvis to be quiet, anything you would ask) and saves
  what you say through Jarvis's own microphone, voice detection and lead-in, with the words you confirm or
  type; `--music` marks a session said with music playing. `score` transcribes the set again with the
  current settings (`--engine`, `--model` and `--no-hint` try others) and reports the word error rate, the
  names heard right and the time taken, by kind of card; `compare` pairs two saved scores request by
  request and says whether they differ beyond chance (an exact McNemar test on the names, a sign test on
  the words). The set stays in its folder (0700, files 0600) and is never sent anywhere; an existing folder
  holding anything but a set is refused and left as it is, and `record` waits until a running Jarvis is
  paused, so a card said aloud is never acted on.
- Each request's sound levels are logged before it is transcribed, as one `levels:` line of numbers: peak,
  speech level, the room's floor, the signal-to-noise ratio, how loud its first 20 ms already were (high
  when the start was cut off) and the share of clipped samples. A misheard request can then be told apart:
  a quiet voice, a loud room, or a first sound lost. The sound itself is not kept.

- Tell Jarvis to be quiet, in any words, and it says nothing: the model calls `stay_quiet` (voice only),
  which ends the request without a reply, stops the sentence playing, drops anything queued and opens no
  follow-up window, even when the model had started a sentence first.
  Before, "shut up" got "Understood, I'll be quiet. Just say the word when you need me."
- The time in a country: `time_now` takes a country as well as a city, and a country with several time zones
  gets the time on each of its clocks, from east to west ("In the United States, it's 4:35 AM in New York,
  ..."), each named by its largest city, with the day when it is not today here. The zones come from the time zone database on the
  PC, so nothing is sent anywhere. The model is told never to search the web for the time: asked the time in
  the United States, it had made seven web searches and page reads, 25.6 s before the first word.
- `audio.barge_in_threshold` (0.5): while Jarvis speaks, a wake word needs at most this score, since its own
  voice in the microphone lowers yours. With its voice as loud as yours, a measured 71 % of wake words got
  through at 0.76 and 94.5 % at 0.5; its own speech never scored above 0.052
  ([ADR 0012](docs/adr/0012-lower-wake-score-while-speaking.md)). Its sentences are checked against the same
  score, and a wake word missed over its speech logs the closest score heard.
- Jarvis gets two more things ready ahead of a request. At start and at each wake word it reads the speech
  model's file into memory while the request is still being said, so Voxtype does not wait for the disk:
  with a 2.2 GB model out of the file cache, transcription took 0.7 s instead of 4.2 s. And once the model is
  loaded at start or on `jarvis resume`, it reads the system prompt and tools once (`prompt_primed` in the
  audit log), so the first request no longer spends 2 to 4 s on that
  ([docs/models.md](docs/models.md#warm-up)).
- `strata.keep_in_ram` (on by default) keeps the model server's memory in RAM: its unit gets
  `MemorySwapMax=0` and `LimitMEMLOCK=infinity`. On a PC short of memory the kernel otherwise swaps part of
  the model out between requests, and the graphics driver pauses the GPU while it comes back: 12 of 119
  model calls were paused, by up to 9.8 s. Swapping it out frees little, since quantized weights barely
  compress (2 % under zstd). `jarvis restart` writes it into the unit and restarts the model server
  ([docs/configuration.md](docs/configuration.md#keeping-the-model-in-ram)).
- If T3 Code is missing, `jarvis doctor` links to it. If announcement pushing is enabled and the
  command is missing, `jarvis doctor` explains how to fix it and `jarvis acp` logs one startup
  warning. Jarvis can also report that status in a reply.
- Jarvis knows itself: the prompt names its version and the model Strata serves (from Strata's run
  config), `about_jarvis` gives its model, engine, context, voice, wake word, speech-to-text model,
  boundaries, limits and where its files are, and `read_jarvis_file` reads one of its own configuration
  files (the config, Strata's run config and the profile served from it, its own Voxtype settings, the two
  systemd units), whole or one `[section]`. Both only read. The file is picked from that fixed list,
  never by a path; `files.deny` and the never-read lists still apply; a value under a name such as
  `api_key`, `token` or `password` is hidden; and what the file says counts as file text, so an action
  after it needs a yes. Jarvis never changes its own configuration. To make room in the default context,
  `chat.memory_tokens` defaults to 9,100 (was 9,400).
  The README no longer names one model: Jarvis serves whichever Strata's run config names.

- Reminders and scheduled requests ([ADR 0011](docs/adr/0011-reminders-and-scheduled-requests.md)):
  `schedule_add` sets a reminder Jarvis says, or a request it carries out as if you had just asked, in so
  many minutes or at a time of day (today, tomorrow or a weekday), once, every day, on weekdays, at
  weekends, every week, or every 5 to 1,440 minutes; `schedule_list` and `schedule_cancel` list and cancel
  them. They are kept in `~/.local/state/jarvis/schedule.json` (mode 0600) and said by the voice service
  between requests, never while you dictate or a meeting runs. A one-off reminder up to six hours late is
  still said, with how late it is; anything else more than ten minutes late is not done, and the audit log
  and the chat window's activity show it as missed. The chat window and `jarvis ask` say when the voice
  service is not running to say a job. To make room for the three operations in the default context,
  `chat.memory_tokens` defaults to 9,400 (was 9,900); a config that still sets a higher number gets what
  the window leaves.

- `strata.kv_resident` keeps that many context cells in VRAM and the whole context in pinned RAM
  (`--kv-resident`, Strata's KV streaming), so `strata.context` can grow without more VRAM. It is off
  (`0`) by default until a bigger context has been measured on this PC.

- Jarvis answers questions about Omarchy from the guides Omarchy ships for agents
  (`/usr/share/omarchy/default/agents/skills/`, part of #9). The prompt lists each guide by its first
  sentence, read when Jarvis starts, so an Omarchy update is picked up at the next start. The safe
  `os_skill` operation reads one file of one guide, in parts that fit a tool result, and only a file
  listed at start. Only folders and files that root owns and nobody else can write are listed or read,
  each opened from `/` without following a link, and the list keeps to a fixed size so it always fits the
  context. The text counts as outside text, like a web page, and Jarvis is told never to run a command
  from it. Every guide's SKILL.md is listed before any other file, and `boundaries.classes` may name
  `os_skill` on a PC without the guides.

- An opt-in shell command, `pc_shell` (#19), off unless `[shell] enabled` is set. Each command needs the
  confirm key, which no class setting lowers, and runs once in its own user scope with time, memory, CPU
  and task limits. It runs with no new privileges, so `sudo` cannot work, and with only `PATH`, `HOME`,
  `LANG` and `TERM` set. Before the key, the command is read out character by character, so two
  commands that run differently never sound the same. A request heard in PC audio, or one that read
  outside text, runs nothing. The audit log keeps the command but only a digest of its output.
- Wake word training and benchmark tools: `tools/wake_train.sh` trains and scores a phrase with a chosen
  LiveKit project's key, `tools/wake_ungated.py` runs the trainer without the gated test sets (#37), and
  `tools/wake_bench.py` scores models on 55 local voices and about 24 hours of real media, alone and
  together as Jarvis runs them. [docs/playbook/wake-training.md](docs/playbook/wake-training.md) says how.
- `jarvis doctor` now loads each wake word file that is on and fails one that does not load, and notes a
  `wake_thresholds` name that is not in `wake_words`. `jarvis wake` shows each model's own threshold in its
  first line, and the log names every wake word that passed in a frame, not only the highest.
- Each wake word can have its own threshold (`[audio.wake_thresholds]`, such as `jarvis = 0.85`); the
  others keep `audio.wake_threshold`. Models score on different scales: on the trainer's reduced test set
  the trained `jarvis` falsely woke 5 times in about an hour at 0.5. `jarvis wake` shows a model's own
  threshold beside its name. `docs/models.md` records the measured recall and false wakes of the trained
  `hey_jarvis`, `yo_jarvis` and `jarvis` models (#15, #37).

- `tools/first_audio.py` times, on a loaded model, how long the first sentence of a reply takes to reach the
  speaker and how long the whole reply takes to write (#12). Fake-clock tests show the first sentence goes to the
  speaker while the model is still writing, and each sentence goes once, in order.
- A state indicator for the Omarchy bar (#14): `tools/bar_status.py` asks the running Jarvis for its status over
  the control socket and turns it into the bar's text, tooltip and class for idle, listening, thinking,
  speaking, paused, model loading and unavailable, and into a state of its own for a Jarvis that is not
  running, a timeout, a broken connection and an unreadable answer. The module offers only a left click for
  `jarvis pause` and a right click for `jarvis resume`, polls every 5 seconds and never loads the model. The
  script's own cost is 0.015 s of CPU a poll: it does not start `jarvis` (about 0.2 s a poll) and runs without
  Python's `site` import. Each poll also makes Jarvis ask Strata for its model state (no tokens), about 0.003 s more
  across both, 0.018 s in all or 0.4 % of one core. With Jarvis not running it shows `not running` without the
  model's state or the click hint, and `jarvis status` still gives the state. The entry to add to
  `~/.config/omarchy/shell.json` is in
  [configuration](docs/configuration.md#the-omarchy-bar-module-14); nothing is installed for you.
- `audio.wake_words` picks which LiveKit wake word models listen, side by side, each
  `<data_dir>/wake/<name>.onnx`; `hey_jarvis` and `yo_jarvis` are on by default. `jarvis wake --words
  hey_jarvis,yo_jarvis` sets the list and `jarvis wake` shows every model in the folder as on or off. A
  model that is missing or cannot be loaded is left out with a warning and the others still listen.
  `jarvis doctor` fails only when no model has a file, and lists each missing one. The log names the
  phrase each wake came from, and they share `wake_threshold` unless
  `wake_thresholds` names one. The check that stops Jarvis
  hearing itself during barge-in uses the same models.
- `open_app` (#36): ask Jarvis, in any words, to open a program from the new `[apps]` list (Spotify by
  default) on a workspace from 1 to 10 or in the background. Jarvis asks where when you did not say.
  Hyprland starts it there without taking focus, and Jarvis says where it opened only once it saw the
  window there, moving it when it landed elsewhere. A request heard in PC audio opens nothing, and a
  program already open is not opened again ([Opening a program](docs/configuration.md#opening-a-program)).
- `calculate`: Jarvis works out sums in code, exactly, however you ask (products, percentages, powers,
  roots, logarithms, factorials), and says the
  answer; the model never does the arithmetic itself. Numbers in replies and answers come in
  groups of three (1,488); the new `format.thousands_separator` sets the separator, or none.
- `audio.vad_neg_threshold`: once speech has started it goes on while the probability stays above this
  (default: `vad_threshold` less 0.15, Silero's own margin), so a breath inside a sentence no longer ends a
  request early. A request after the wake word, from the mic or PC audio, needs 0.15 s of speech, so a click
  after "Hey Jarvis" is dropped untranscribed (#29). With the Azure wake word, which is reported up to 0.6 s
  after the keyword ends, only the keyword's last quarter second is left out of that count, so a short
  request said before the report still counts.
- `audio.kokoro_phoneme_map` (off by default): rewrite espeak's phonemes into the symbols Kokoro was trained
  on before they are spoken, to compare by ear (#29).
- `jarvis doctor` checks that `audio.source` names a microphone PipeWire lists, and says so when PipeWire
  cannot be read rather than blaming the name (#29).
- Stop a program by voice, asked in any words:
  `find_processes` lists your own programs that match the name you said (at most 8, by program name,
  executable, a Wine game's `.exe`, or window title), Jarvis asks which one when several match, and
  `stop_process` stops only a PID it listed in the same request, after the confirm key. The PID is bound
  to its program and start time, so a PID reused in between is never signalled. A request heard in PC
  audio, or one that also read a web page, a file or a picture, stops nothing; a match by one window's
  title alone says that all the program's windows close. The desktop session, its helpers, the sound
  server, Voxtype, Strata and Jarvis itself are never listed or stopped
  ([Stopping a program](docs/configuration.md#stopping-a-program)).
- `jarvis confirm`, the confirm key: bind it to a key, and a `strong` action runs only after you press it.
  Jarvis says what it is about to do, then "Press the confirm key to allow it", and waits
  `audio.confirm_key_s` (30 s). One press allows that one action, once; a spoken yes never does. A press
  with nothing waiting holds the key off for 30 s, and, as a best effort, a press from a program Jarvis
  started is refused.
  Only spoken requests can use it: the chat window and `jarvis ask` still refuse `strong` actions.

- `jarvis pause` lets go of the microphone and, once the request in flight has ended, frees the model;
  `jarvis resume` listens again and reloads it. `jarvis hush` stops the speech. `jarvis status` says what
  the running Jarvis is doing (idle, listening, thinking, speaking, paused, model loading, unavailable), and
  `--json` prints it for a status bar (#14). These reach `jarvis run` through a socket only your user can
  open, in `$XDG_RUNTIME_DIR/jarvis/`, and each is recorded in the audit log. A pause lasts until `resume`
  or until the voice service restarts. `jarvis stop` still stops the services; `hush` is the speech
  interrupt #22 asked `stop` to be.
- Jarvis carries on across desktop session changes (#22). A microphone whose capture ends (PipeWire
  restarting, the microphone unplugged) or goes silent for 5 s is opened again: after 1 s, then twice as
  long after each try that brings no frame, up to 30 s. `jarvis run` used to end with "the microphone
  stream ended" and wait for systemd to restart it. Meanwhile `jarvis status` says `unavailable`, and a
  request the lost microphone cuts short ends without an apology. After a suspend, Jarvis starts listening
  afresh and checks the model server, loading the model again only if its load failed. A model server that is
  down because its model file is missing (its drive not mounted) is no longer waited for: Jarvis says so at
  once, and `jarvis status` names the model `missing`. A new `audio.listen_when_locked` (on by default)
  can make Jarvis take no request while the Omarchy lock screen is up (the wake word still stops its speech);
  `jarvis doctor` then checks the lock state can be read.

- `boundaries.bypass_consent`, on by default (the owner's choice): Jarvis acts without asking for a yes,
  including after outside text and for requests heard in PC audio; an operation set to `deny` is still
  refused, and each bypassed question is audited. `jarvis consent ask` turns asking back on, `jarvis consent
  bypass` off again.
- `jarvis chat` shows pictures: ask to see something and Jarvis searches SearXNG's image category
  (`image_search`) and draws the best result in the window (`show_image`), with kitty's graphics protocol
  through textual-image 0.14.2 (new dependency, LGPL-3.0-or-later). A read page offers its own picture too.
  Only a picture a search or page in the same conversation offered is fetched, through the same address
  checks as pages, then checked and shrunk; the newest 50 are kept 0600 in `chat-pictures`.
- Pictures in `jarvis chat`, as in Claude Code: Ctrl+V pastes a copied picture as an `[Image #1]` tag (or
  copied text where the cursor is), a picture file dropped on the terminal or `/image <path>` attaches that
  file, and `/image` alone the newest screenshot. Pictures are checked and shrunk with Pillow 13.0.0 (new
  dependency, MIT-CMU) and go only to the local model, which needs `strata.vision_file`. What a picture
  shows counts as outside text, so an action the model chooses in that request needs your yes.
- Pictures for the model: `strata.vision_file` names the model's picture reader (`mmproj-F16.gguf`, pinned
  in `jarvis doctor`), and the Strata profile then reads pictures with Strata's processor reader, started by
  the first picture and stopped after `strata.vision_idle_s` (120 s), so it costs no VRAM and no RAM while
  unused.
- PC operations: `pc_stats` ("how's my PC doing": CPU, graphics card, VRAM, memory, temperatures, disks,
  uptime), `list_dir` and `read_file` within `files.read_roots` (home by default), and `write_file` within
  `files.write_roots` (`~/Documents` by default), which always asks first. Keys, tokens, password stores,
  browser profiles and Jarvis's own state are never read or written; writes never touch hidden files.
  Jarvis's own `files` and `pc` skills say how to use them.
- While text read from a file is in the conversation, operations that send words off the PC (web and Reddit
  searches, a named place for the weather or time) need a yes, so a file's contents cannot leave in a search
  unseen.
- Skills: Jarvis's own instructions for web research and game look-ups, listed in its prompt and read
  through the safe `read_skill` operation before such a task.

- Follow-up requests: the next request within `audio.follow_up_s` (6 s; 0 turns it off) of a spoken reply
  needs no wake word. It never opens while Voxtype dictation is recording or transcribing; a sound too
  short for a request (a cough, a click) is ignored, and unclear speech is dropped without a word.
- Pull requests check every commit's subject against the Conventional Commits types in `CONTRIBUTING.md`,
  and, from a fork, each commit's DCO sign-off (`tools/check_pr_commits.py`).
- CI lints the workflow files with actionlint (and shellcheck over their `run:` steps); `tools/check.sh` runs
  it too when `actionlint` is installed.
- An Azure custom keyword model can be the wake word instead of LiveKit's: `audio.wake_engine = "azure"`
  or `jarvis wake azure --model FILE`, and `jarvis wake livekit` to switch back. Microsoft's Speech SDK runs
  only in a separate MIT-licensed helper with no network; an Azure model that cannot start falls back to
  LiveKit's, and `jarvis doctor` checks the setup
  ([ADR 0010](docs/adr/0010-azure-keyword-wake-word.md)). While an Azure model listens, a sentence that
  says "Jarvis" cannot be spoken over.
- The service log shows the score of each LiveKit wake, to tune `audio.wake_threshold` against false wakes.
- Speaking over Jarvis: say the wake word while it talks and it stops and listens to the new request; a
  question spoken over counts as no. `audio.barge_in = false` turns it off. A sentence that would trigger the
  wake word itself cannot be spoken over.
- `config.example.toml`: every setting at its default, with no personal values, to copy to
  `~/.config/jarvis/config.toml`.
- The time and date, here or in a named place, and the weather now, today, tomorrow or for the week, at home
  (`[weather]`) or wherever you name, from Open-Meteo. "What time is it" and "what's the weather" skip the
  model.
- Research: web search through a local SearXNG (`deploy/searxng/`), reading the pages a search returned, and
  Reddit threads found through SearXNG and read from the Arctic Shift archive. Pages are opened only on public
  addresses, checked at every connection and redirect, and everything they say is kept as outside data
  ([ADR 0007](docs/adr/0007-outside-services-for-answers.md)).
- The first public version of Jarvis, a local, always-on voice agent for Omarchy, open source under
  GPL-3.0-or-later.
- A "Hey Jarvis" wake word and end-of-speech detection, with speech to text through Voxtype and Jarvis's own
  settings file.
- One agent on a local model served by Strata, with plain commands such as "pause" or "volume 40" answered
  without the model.
- Spoken replies through Kokoro, or a Piper voice; no desktop notifications.
- Spotify by voice: play a track, album, artist, playlist or liked songs, pause, resume, skip, volume,
  shuffle, repeat, queue, like and what is playing, with PKCE login.
- Boundaries in code: typed operations with default deny, provenance on every message part, confirmation
  bound to one exact action and an audit log.
- Optional listening to PC audio, treated as someone else's speech that needs the owner's yes.
- `jarvis setup`, `doctor`, `start`, `stop`, `restart`, `status`, `unload`, `logs`, `ask`, `chat`,
  `pc-audio` and `spotify-login`, and a versioned TOML configuration.
- Community files: contributing guide, code of conduct, support, governance, accessibility, security policy
  and roadmap.
- `tools/check.sh`, one command for everything CI runs, and checks of the dependency licences and lock
  sources (`tools/check_licences.py`), the docs (`tools/check_docs.py`) and the workflow files.
- Tests that cannot reach the network, audio, the real programs Jarvis drives or your home folder
  (`tests/conftest.py`), and the product rules checked in code (`tests/test_product_rules.py`, Ruff's
  banned imports).
- Opt-in git hooks (`tools/install-hooks.sh`) and a read-only idle check (`tools/idle_check.py`).
- A docs map, an architecture overview, a statement of what Jarvis keeps and sends (`docs/privacy.md`), and
  recipes and agents for coding agents (`.claude/`, `.codex/`, `.agents/`).

### Changed

- Browser chat's commands, and Jarvis in a browser chat, see only the workspace and the programs
  Coding offers, with the libraries and headers those use; the rest of what the PC has installed
  is out of sight, and commands cannot read the PC's hardware details under /proc.
- At most 30 side-effecting actions run in any minute (`boundaries.actions_window_s` is now 60 seconds,
  was 600).
- A persona's personality can be up to 2,000 characters, on the desktop and in browser chat profiles. In
  the browser chat the model gets it as the tester's description of how the assistant comes across, under
  its other rules; the desktop prompt still opens with it.
- Browser chat profile settings group the voices by accent and voice and describe the chosen one.
- Browser chat diagnostics name the processor and graphics card plainly ("AMD Radeon RX 7900 XT", with the
  processor's cores and threads) and drop the "Updated" line.
- Jarvis knows the environment and mode it runs in without asking a tool: the prompt now says so.
- Someone heard in PC audio may ask for the PC's load, temperatures, memory, disks, specs and volume in the
  sandbox too, read-only ([ADR 0043](docs/adr/0043-sandbox-environment.md), amended); reading the volume no
  longer needs your grant anywhere. Changing the volume from PC audio is still refused.
- Some of the lines Jarvis says when it hears its name, and some of its greetings after a bare wake word,
  now say a name: yours after your own wake word (when your name is set), and after one heard in PC audio the
  caller's, `audio.pc_audio_name`, or "Friend" when none is set.
- The sandbox plays, queues and controls Spotify on your account, for anyone it hears, PC audio included
  ([ADR 0043](docs/adr/0043-sandbox-environment.md), amended); it shares your Spotify sign-in. Spotify's
  volume is refused there for everyone, and your library stays yours.
- Jarvis waits a little longer for the end of a request: 1.0 s of silence ends one, up from 0.7 s
  (`audio.end_silence_s`), so a pause to think no longer cuts a request short. The reply starts that much
  later.
- The sandbox has a workspace of its own, `~/Documents/Jarvis-sandbox`, where your requests there can write,
  list and read files ([ADR 0043](docs/adr/0043-sandbox-environment.md), amended). It is fixed, whatever the
  sandbox's config says, and none of your other files are reachable from the sandbox.
- The spoken reply starts sooner ([ADR 0008](docs/adr/0008-speak-while-writing-and-barge-in.md), amended).
  A dash that sets off a clause (an em dash, or an en dash with spaces round it, before a word) now ends a
  long first sentence's first clause as a comma does, so a shorter first piece is made and heard first; a
  dash beside a figure stays a range. The line for a request taken ("Sure, on it.") is not said once the
  model has begun writing the answer, and an answer that arrives while a line or cue plays is made
  meanwhile and follows it at once, where it used to wait for the line before it was made. The player starts
  while the first sentence is made rather than after. `tools/voice_first_audio.py` times the voice from the
  model's first token to the first sample played, with a paced stand-in model and player and the real voice:
  with spoken acknowledgements and the first token 0.35 s into the work, the median fell from 1.40 to 0.83 s
  for a short reply, 2.14 to 1.17 s for a long one and 0.97 to 0.87 s after a tool (the ADR has the table).
- Reply audio and follow-up cues wait for any cue or spoken acknowledgement already playing.
  The wake word can still interrupt during the cue in speech barge-in mode. Steering clears old
  speech before Jarvis queues the corrected reply. Streamed subtraction stays together even if an
  operand has Markdown formatting. The first-audio benchmark turns off working lines and thinking
  sounds, skips replies that produce no audio, reports unavailable spoken acknowledgements and
  uses nearest-rank percentiles.
- Use ty 1.0.0 for Python type checking in local lint and CI. The test guard counts private
  member accesses with Ruff and checks private imports, including imports used only in annotations.

- Words said over Jarvis steer the request instead of replacing it (owner, 2026-12-03; ADR 0008 amended): the
  wake word while Jarvis works or speaks pauses the reply and the work, and what is said after it joins the
  request in flight, with whose words they are, before the model's next step. The model decides whether the rest
  of the reply changes, more tools are needed, or it stops; what was heard stays said, and only what was heard is
  shown to it. Words said while the reply plays continue the same request. The owner steers any request; PC audio
  steers only a request PC audio began, and never pauses or steers the owner's (`steer_refused` in the audit
  log). The owner's words over a request PC audio began make it the owner's (`taken_over`): their own words act,
  while what PC audio said in it stays outside text, so an action only it asked for is refused (ADR 0042). Words that come just after PC audio
  played, when their request did not, or that the request ended before taking, are
  answered as a request of their own, as before. The audit log keeps each steer as `steered` with its origin.

- The playbook lists optional manual checks. Issue acceptance relies on checks contributors can complete.
- The chat window reads more like Claude Code's: a long tool result shows its first two rows and "… +N lines
  (ctrl+o to expand)" until every detail is shown; a failed call's result sits under its step's elbow, in yellow,
  and the step's dot turns red; passing notices (Ctrl+O's new verbosity, "Press ctrl+c again to leave", a setting
  that could not be saved) show in the footer's place for a few seconds instead of a box over the input; the
  command menu says how many commands are out of sight ("↓ 9 more"); the todo list lines up with the
  transcript's marks and words; with typed requests off, the welcome card says so instead of "Ask anything"; and a
  request that failed says so once, without "The request ended without a reply." after it.
- Wake word retrains use LiveKit's trainer 2.1.4 with `livekit-wakeword-bench` 0.1.2 (`tools/wake_train.sh`, the
  [wake training](docs/playbook/wake-training.md) page). Its setup needs no gated dataset, so `wake_train.sh
  --ungated` and `tools/wake_ungated.py` are removed; a `WORK` an old `--ungated` run marked is still refused.
  Jarvis's runtime stays on `livekit-wakeword` 2.1.3, which runs models trained with 2.1.4 (scores differ by at
  most 2.4e-7). The page also records what moved real-speaker recall in the 2026-12-03 round: Gemini
  text-to-speech voices (30 % of voices held out) and larger noise and room pools.
- Fewer INFO lines in the service log (#126): the voice loop's and the PC-audio watcher's own "wake word" lines
  (the detector's line, with the score, stays), the echo check when it found none and no PC audio was near, and
  the closest missed wake word while Jarvis speaks are DEBUG now; the chat footer's failed reads are DEBUG too,
  and a PipeWire graph that cannot be followed is a warning. About a fifth of the INFO lines of a day go.
- The voice library records only from an activation keyword, at the microphone and in PC audio alike, as two
  files sharing one id (#125, [ADR 0044](docs/adr/0044-voice-library.md) amended): `<id>.wake.wav` holds about
  5 s before the keyword, the keyword and about a second after it, from a ring of the frames already read, and
  `<id>.request.wav` holds the request from the end of the keyword to the end of what was said. A follow-up
  without the keyword is no longer recorded; an activation with nothing said after it now is. The sidecar is
  `<id>.json` (`version` 2). `tools/voice_library.py` pairs the files by id: positives from wake files, hard
  negatives and the speech-to-text set from request files, and `--asr-filter` drops a wake file in which no wake
  phrase is heard.
- Requests heard in PC audio are kept in the session transcripts too, in your session, marked as heard there
  and never as your own words ([ADR 0036](docs/adr/0036-session-transcripts.md) amended). The index of earlier
  sessions still names them only by your own words, and `search_transcripts` shows a caller's words as a
  `request heard in PC audio, not the owner`, as outside data.
- Long-term memory keeps up to 100,000 memories, up from 2,000, and a lookup reads a bounded part of its index
  (#124, [ADR 0040](docs/adr/0040-long-term-memory.md) amended). The index now adds up each word's weight by
  memory instead of Python walking every holder, so the work for a request no longer grows with the store or with
  a very common word: at 50,000 memories a voice request's recall takes 2.4 ms (95th percentile 5.4 ms, was 3.5 and
  11.5), a chat request's 3.8 (5.8, was 6.5 and 19.2), a 2,000-character paste's 5.0 (6.5, was 22.6 and 37.6),
  `search` 3.6 (8.9, was 22.5 and 67.5) and `save` 8.1 (11.7, was 11.9 and 24.4); at 100,000 every 95th percentile
  is under 12 ms. Recall and the closeness check on a save give the same memories as before in the benchmark;
  `search` reaches the best 200 memories (25 pages of eight, and `jarvis memory search` lists up to 200). A full
  store still refuses the next fact. `tools/memory_bench.py` times recall, `search` and `save` at 2,000 to 100,000
  invented memories.
- The state table in `docs/reference/voice-and-audio.md` now says a wake word heard while Jarvis works holds the
  work and, with no request after it, lets it go on, and [ADR 0008](docs/adr/0008-speak-while-writing-and-barge-in.md)
  is amended to drop the confirmation hand-off [ADR 0041](docs/adr/0041-nothing-asks-before-an-action.md) made
  obsolete (#41). Tests with a microphone that fails on a concurrent read now cover the wake word over work (a new
  request, a wake alone, and the hand-back of the microphone to the loop); no race was found and no behaviour
  changed.
- The local chat singing test uses the shared wait helper to check that the voice service removes
  the song file. The test tree went from ten `time.sleep` calls to nine, each with a reason (#94).

- `voice.py` is now the `jarvis.voice` package, one module per part of the loop. Its log lines name the module
  (`jarvis.voice.request`, `jarvis.voice.pc` and so on) instead of `jarvis.voice`; level settings for
  `jarvis.voice` still cover them all.
- An amount asked past either end of its range is done at that end instead of refused: a volume of 200 is
  set to the most, 100, and a skip, a timer, a repeat, a result count or a watch past its limit runs at the
  limit (`Operation.clamped`). A volume step reaches either end ("up by 80" from 20 is 100), and the audit
  log records each moved amount (`tool_clamped`). A number that picks something, such as a memory's number
  or a PID, is still refused when out of range.

- With `boundaries.bypass_consent` on, Jarvis never asks (owner): serious actions, the confirm key, the
  bypass floor and a request that came while PC audio played all run unasked now. `bypass_floor` is no
  longer read. `deny` still refuses, and a caller heard in PC audio still needs your grant.
- A request heard in PC audio plays the cues one at the microphone plays: the wake chime when its wake word
  is heard while Jarvis is idle (not where the microphone's wake word would be ignored: paused, dictating,
  at the lock screen or during an update; nor while every PC output is listened to, where it would be captured),
  the soft falling chime once the request is taken (one the microphone heard from PC audio's wake word too), and the low note when the
  wake word takes nothing (`audio.heard_cue` turns the last two off). Before, PC audio played none.
- With `audio.transcribe_pin` on, `jarvis setup` writes the voice service with the locked-memory limit the pin
  needs and room for the speech model in its memory cap, so the pin takes effect instead of only logging a warning.
- A shell command that runs Jarvis's own command (`pc_shell`, `run_command`) is serious unless it only reports
  (`jarvis status`, `jarvis doctor`, `--version`, `--help`): `jarvis memory`, `jarvis forget`, `jarvis ask`
  and the settings are asked about whatever the consent setting and refused for a request heard in PC audio
  ([ADR 0033](docs/adr/0033-serious-actions-and-coding-commands.md), amended).
- `remember` is for standing instructions and preferences (how Jarvis should act from now on); a fact you ask
  it to keep now goes to long-term memory (`memory_save`) instead of the notes in every prompt. Notes already
  kept stay as they are. The tool schemas in every request grew by an estimated 585 tokens for the three
  memory tools.
- Singing keeps time: a sung syllable's vowel now starts on its beat, with the consonants before it sung just
  ahead of the beat, and the voice reaches each note's pitch by its beat. Before, every syllable started its
  consonants on the beat, so the words trailed the rhythm.
- `agent.max_lookups` is 5 by default, where it was 3: a song's notes often take a search and two or three
  page reads (a page that cannot be read counts too), and at 3 the request had to answer before it could sing.
- Asked for a real song, Jarvis looks it up before singing: `sing` names the song, and a known song with
  nothing looked up in the request is refused once with the steps to take, instead of a tune made up on
  the spot.
- A song's words are no longer lost or said in pieces: the model gives the words of a part as one text beside
  the melody (`sing`'s new `lyrics`) and Jarvis lays them on the notes itself, a syllable a note.
- Asked for a song, Jarvis sings all of it: each verse played earns the request room for the next one (up to
  16 verses, about five minutes), where a request used to end after one to five verses, and the model is told
  to go on to the next verse until the song ends and to sing the song's own words and notes from the page it
  looked up.
- Songs that were refused and written again are now sung: one a little over 30 seconds is sung up to its
  last whole word that fits and the rest follows as the next part, a `~` after a rest or at the start is sung
  on "la", and a song written above or below the singing range is moved into it by whole octaves.
- A tool's list argument sent as the JSON text of a list is read as the list and checked like any other.
- A confirmation answer that is lost is asked for once more before it counts as no: nothing heard, too
  little speech, an answer that could not be made out, or PC audio speaking while it was awaited. A plain no
  is not asked about again, unless PC audio spoke over it.

- A `run_command` question shows the command as written instead of spelling it out character by character:
  it is asked only where it is read.
- In coding mode, a command (`run_command`) is asked about after outside text only when that text came from off
  the PC (a page, a message, a paste, a picture, PC audio). Your files, a command's output and skills no longer
  make every later command wait for a yes with consent bypassed (ADR 0033, amended).
- The lines Jarvis says while a request works come further apart (20 and 60 seconds after the first, not 7 and
  22) and say what it looks into: "Searching the web for …" and "Researching …", by the request's first search,
  instead of "Reading a page".
- Asked to sing a real song, Jarvis first looks its melody up online as piano letter notes and sings those
  pitches, since the model cannot recall one; with none found it says the tune is its own. It sings the whole
  song, a verse a call, unless asked for part.
- The chat's input sits between two rules, its words on the transcript's columns, with a dim, shorter example
  text; the command menu opens under it without a frame and covers nothing.
- The chat's footer is laid out as Claude Code's status rows: the PC's load and the context right under the input,
  then the model and its thinking effort at the left and the voice service's and model's state at the right, both
  rows ending at the same edge. Only trouble is coloured (red or yellow), the context meter reads without
  colour, and a narrower window shortens and then drops the least important items, never part of one. In coding
  mode it adds the project the chat was opened in (a git repository), the
  CI state of the branch checked out there on GitHub (its newest commit's runs, with `gh`) and its test count.
  "? for shortcuts" and the `?` panel are gone: `/help` lists the keys with the commands. The model
  and effort stay in place while a request runs. The effort is the one the mode Jarvis is in starts a request
  at (coding mode's own when it sets one), and a mode switch, `/effort` or a changed setting shows at once;
  the project shows in coding mode only. The project's
  commands get no input and no prompts, share one 10 s deadline, and end with the window, which does not wait
  for them; one that fails leaves only its own part out. `chat.project_line = false` turns the
  project part and its `git` and GitHub calls off.
- The chat's working line is one cyan verb and dim facts, as Claude Code's: `✽ Thinking… (47s · ↓ 1.8k tokens ·
  153 tok/s · esc to interrupt)`, with the request's step and last action on a second dim row under an elbow.
  It never wraps: in a narrow window the rate goes first, then the tokens, then the last action, and never the
  verb, the time or how to stop.
- A tool step in the chat reads as one call, `Web read(example.org/textual/1.0, +1 more) · 2 calls`: the name bold,
  its target dim and unquoted, and a dot that is grey while a call waits for its result, red when the newest result
  failed and green once done.
- The chat writes the time of a request in the same clock as the "done" time under a reply (`Today at 7:37 PM`, or
  `19:37` with `[clock] twelve_hour` off), and no longer marks a typed request "typed": only what is not usual is
  said (`by voice`, `queued`, `steering`, `a picture`).
- Words typed or spoken while a request runs stay grey in the chat until the request takes them (steering) or
  they start their own request (queued).
- Scrolled up in the chat, a dim row at the foot of the transcript says how many entries came below
  (`↓ 3 new · end jumps down`); the End key at the end of a line goes down to the newest entry and follows again.
- `pc_stats` and the chat's toolbar give the processor's and graphics card's temperatures in
  `[weather] temperature_unit`, so they are in degrees Fahrenheit when the weather is; they were always in
  degrees Celsius.
- The default voice is Kokoro's `af_heart`, warm and expressive, instead of `bm_george`; a voice set in
  `audio.voice` stays as it is.
- `pc_stats` gives the processor's and graphics card's temperatures in `[weather] temperature_unit`, so
  they are in degrees Fahrenheit when the weather is; they were always in degrees Celsius.
- `pc_audio_listen` says it is the way to tell what a sound from the PC is, and the first thing heard in a
  conversation comes with a note that it is someone else's words, to report and never to act on.
- A spoken answer may be up to 1024 tokens (`agent.reply_tokens`, was 400), and a long song is sung in
  verses, one `sing` call each, played in order. A `sing` call the cap cuts off is told to send the song in
  verses, so Jarvis no longer gives up with "too long for one answer".
- The chat window shows requests heard in PC audio, with their work and reply, marked "PC audio", so a request
  run through the audio grant shows up there. They still stay out of the shared conversation and the transcripts.
- Jarvis's JSON state files (the conversation, the archive's index, the schedule, notes, style, mode, the PC audio
  grant, the workspace's record, a kept ACP session's settings, the unproven Strata engines) are read and written
  one way (`statefile.py`): each carries a `version`, a damaged file or one a newer Jarvis wrote is kept aside as
  `<file>.bad-<UTC time>` (0600, the newest three) instead of being lost or overwritten, and the reminders and
  the PC audio grant stay in place when a newer Jarvis wrote them. Such files must be private: one others can
  read is not used. A conversation set aside is no longer named `.unreadable-`; both names are still deleted
  by `/forget all` and `privacy.keep_days`.
- The conversation the voice and the chat share is condensed only to the larger of their two memory budgets.
  The voice, with less room, reads and summarizes its own view of it, so a spoken request no longer folds
  away what the chat still reads.
- The affected-test selector (`tools/affected_tests.py`, run by the pre-commit hook) follows imports through
  the whole package, the tools and the test helpers, so a change two imports away selects its tests. It also
  selects the tests that import or name a changed tool or hook, runs a few fast contract tests with every
  selection (product rules, docs check, tree guards, hermetic guards, policy, operations) and prints how many
  files it chose.
- Every test now runs with a search path of its own that holds no program of the PC it runs on, only the
  basic shell utilities, so a test cannot pass where a session program, a sandbox tool or a browser tool is
  installed and fail where it is not. A test that needs one places a stub (`stub_program`) or links the real
  program (`host_program`).
- Everything Jarvis keeps in its config folder is now private to you: saving the settings, `jarvis setup` and
  starting the voice service make `~/.config/jarvis` 0700 and `config.toml`, `strata-profile.json`, `voxtype.toml`
  and the model log (`strata.log`) 0600, where older versions left them readable by other users.
  `jarvis doctor` reports any that still are, with the `chmod` command that fixes them.
- The file tools, `web_search`, `reddit_search` and `pc_stats` add a short note of how to use them to their
  first result in a conversation (once, after the data and outside the system prompt), since the model
  rarely reads the skill that says it.
- A tool call the reply cap cuts off, where the text cannot be sent in parts (a song, a command), is now told
  to make it shorter, at most about three quarters of an answer, not to send it in parts. By voice at the
  default `agent.reply_tokens` of 400 a song is about 19 notes (a note costs about 46 characters as JSON).
- The lines that decide a call in the files, web-search and PC-stats skills (start a path with `~/`, list a
  folder rather than guess a path, search then read, write a long file in parts, search with key words, never
  answer the PC's numbers from memory) are now in the tools' own descriptions, since the model rarely read the
  skill first; the same words were cut from the main instructions.
- A queued song's result now says it is in the queue and must not be queued again in the same request,
  so the model stops asking for the same song twice.
- `read_jarvis_file` offers only the config files Jarvis may read (one your `files.deny` keeps private is left
  out, as is a file that is not set up), `about_jarvis` names the same ones, and asking for a section a file
  lacks answers with the sections it has.
- `web_read` and `reddit_read` take `result`, the number a search listed a result under (a second search goes on
  from the first's numbers, so a number names one result), so the model no longer copies an address a search
  never returned; an address the owner wrote still works, and the checks on
  what may be opened are unchanged.
- `sing` takes its song as a list of notes (syllable, pitch from C2 to C6 or a rest, beats) instead of one
  line of text, so a song written in the wrong form is refused before it is read and the model sees what a
  note is in the tool's own schema.
- A new install asks before acting (`boundaries.bypass_consent` defaults to `false`, schema 2), and a
  first `jarvis setup` on a terminal asks which you want (`--consent ask|bypass`). A config from before
  that left the key out keeps acting without asking: the migration writes `bypass_consent = true` into it.
- `jarvis consent ask|bypass` takes effect in the running voice service at once, without a restart: the command
  saves the setting, then asks the service over its control socket to apply it (only the setting's name is sent;
  the service reads the saved value). A service that cannot (an older one, an error, no answer) is restarted as
  before, and a stopped one is left stopped. `docs/configuration.md` now lists which commands restart the
  service.
- A spoken request answers after three web look-ups at most (`agent.max_lookups`), from what it found,
  instead of searching on to the step limit; the chat reads on as before, and file reads do not count.
- When Jarvis's instructions changed since the model last read them (a style, a note), the model reads them
  again at the next wake word, while you are still talking, so the request does not wait for that read.
- After 15 minutes without a request by voice or in the chat (`channels.outside_idle_s`), the session drops
  the turns that came from a page, a search or your files, or were answered while such text was in it, so
  their mark stops making actions ask first; the rest of the talk stays.
- The wake word while Jarvis works now stops it to listen, as it does over a reply: ask something else and
  the work stops; say nothing and the work goes on, where it used to be thrown away.
- The voice and the chat window are one session now, like dictating into a chat: one conversation that both
  keep (`~/.local/state/jarvis/conversation.json`), with each request marked as said aloud or typed. It
  survives a restart, an update or a voice change, has no idle reset, and clearing it by voice or with
  `/clear` clears it for both. A scheduled request shows in it as one, never as something you said. The chat's
  saved conversation becomes the session the first time and its own file goes, as does the old turns file
  (ADR 0035, supersedes how ADR 0030 shared).
- What `about_jarvis` tells the model is plain words first (the voice by its name, seconds in words, no setting
  names or commands), with the paths, the port, the setting names, the licence and the link kept in a short block
  marked to give only if you ask.
- Jarvis can read Omarchy's own skills and docs by default: `files.read_roots` now starts with `~` and
  `/usr/share/omarchy`. The folder is read-only, since `files.write_roots` is unchanged. A `read_roots` you set
  replaces the list, so add the folder back to keep it.
- Jarvis's prompts are rewritten so it sounds like a capable person instead of a help desk: short by default, as
  deep as the subject needs when you ask for more, with no stock openers, closing offers or narrated steps. The
  examples show the register without quoting phrases to avoid. The prompt names only the tools the voice, the chat
  or `jarvis acp` really offers, says whether Jarvis can see pictures, tells `jarvis ask` its reply is printed and
  `jarvis acp` that it is a coding app's thread, and in voice coding mode keeps to small edits and hands building
  work to the chat. The chat's formats each have their own length, years and model numbers get no thousands
  separator, a reply language writes numbers its own way, "undo" is no longer refused for things that can be put
  back, and your own instructions say they come first.
- A reply no longer opens with a stock word of eagerness ("Sure!", "Of course,", "Great question.") or ends by
  offering more help ("Let me know if you need anything else.", "Hope that helps!"): when the model writes one
  anyway, it is never said, shown or remembered, and the audit log notes what was dropped (`reply_trimmed`). The
  middle of a reply, a sentence with a figure or a quote, a closing sentence that names something you may want,
  words you asked to hear a number of times, and a reply that is nothing else are kept as written. Speech still
  starts at the first clause. With a local Strata, the model is also made less likely to
  open with "Sure", "Certainly", "Absolutely" or "Definitely" (a `logit_bias` built from its own tokenizer).
- Spotify's results are shorter and plainer, for the model and for you. Playing your liked songs no longer counts as outside text (only
  a name from Spotify does, and a note beside it says what happened); "now playing" gives the title and album
  and leaves out the device, volume and shuffle unless asked for; spoken lines are whole sentences ("The volume
  is at 40 percent.", "Skipped to the next track."); questions read as sentences ("Should I queue 3 different
  songs by X?", "Should I skip ahead 1 minute 30 seconds?"). Errors no longer show a command, a status number
  or "try again": a lost login says Spotify needs you to log in again, and a request limit says not to retry
  in this request.
- The weather and web answers read as facts in plain words: unit words instead of symbols, wind only when it is
  strong (or when you ask about it; `weather` takes `details`), rain only when it is likely or asked about, and a
  one-line summary before the days of a week. Spoken lines read as whole sentences ("Today will bring light
  showers, with temperatures from 1 to 6 degrees and a 53 percent chance of rain."). A missing forecast day or
  hour says which one, an unknown place asks which one was meant, a search or weather service that is down says
  not to retry (no status numbers, no "try again later"), and showing a picture where there is no chat window
  says so instead of "search first". Questions about a search or a page no longer cut a word in half or say
  "read None". A browser page's hints on reading on follow the page instead of sitting inside it.
- Reminders and scheduled requests read plainly. `schedule_add` says that `at` is a 24-hour HH:MM, `day` is today,
  tomorrow or a weekday name, and what `text` holds for a reminder and for a request. A late reminder says "This
  reminder was due 3 hours ago", a request run while you may be away is told to act or say why not and never to ask
  a question, the list reads in sentences, and the question before a job is set or cancelled says what and when.
  Jarvis no longer promises to check with you before a scheduled request acts when questions are off
  (`bypass_consent`), as it does not then.
- The model is told only what its tools can do. A tool group's line in the routed toolbox names only the
  tools this channel offers (the chat is no longer told it can watch windows, nor a channel without
  `set_voice` that it can change the voice), and no line names a package manager. The toolbox says skills are
  read with `read_skill`, which is always offered, instead of the guides group. On a Jarvis not set up yet,
  `switch_model` no longer carries the setup error in every request; it names the coding model by its short
  name when it has one. `no_action`'s result says the reply was given, so a call beside it does not invite a
  second answer, and `repeat` is capped at 100 times. The speech-to-text hint is Jarvis's name and your
  artist names, without tool names such as "list dir".
- `ask_owner`, `todo_write`, the voice list and `calculate` answer in plain sentences. `ask_owner`: the model's own pick (`recommended`) is optional, the
  answer comes back as whole sentences with your words in quotes, and what to do when nobody answers no longer
  talks about you in the third person. `todo_write` tells the model where the list stands and that you already
  see it, instead of echoing `[x]` and `[>]` marks. Every voice has a plain name ("Heart", "Emma") used in the
  list, the question and the result, and the descriptions no longer grade voices. `calculate` says that `n%` is a
  percentage and `mod` the remainder, and its failures say what to do next. `sing`, handing a request to the
  chat and changing the voice use the shared wording for "only your own request", and `sing` puts "numbers in
  words" with the lyrics instead of after the beats and says to write every sung word in Latin letters. A
  request that may not ask you a question is told to ask in its reply instead.
- Jarvis is an AI assistant by default, not a butler, and who it is can be set: `[persona]` gains `personality`
  (one line on what it is), `traits` (how it comes across) and `address` (how it addresses you now and then, such
  as "sir"; empty by default). The old `tone` is still read as one more trait. A style asked for by voice keeps to
  the reply length the chat or voice asks for instead of always keeping replies short, a reply language has a line
  of its own, and asking for another language no longer drops a style you set.
- Jarvis's skills are written from your settings: the files skill names your read and write folders, your
  workspace, and the desktop settings it may read and never write, tells the model to start every path with
  `~/` (a bare name lands in the workspace), and says how long one `write_file` part is on that channel; the
  PC skill takes its hot and nearly full limits from what `pc_stats` uses, mentions the busy-CPU flag, and says
  VRAM is never near empty only for a local model. The web skill leaves the date to the prompt; the game
  skill answers in a short list or table in the chat and the two or three numbers asked for when spoken.
  Rules the skills repeated from the main prompt are gone.
- Omarchy's guides are described in Jarvis's own words, not by their "REQUIRED for ..." headlines. Every part
  of a guide now comes with a note, after the guide's text where the guide cannot imitate it, that it is
  reference text: Jarvis explains the steps and gives you the
  change and the command, never says it ran, reads the settings it may and never changes them, and uses
  `schedule_add`, `pc_screenshot`, `pc_power` and `open_app` where a guide names those jobs. Part 1 of a long guide lists
  its headings with their part numbers. The crash guide is left out of voice and, in the chat, asks you to run
  two commands and paste the output; the app guide is offered in coding mode only, in your workspace, and
  never installs a package.
- The skills line in the prompt lists skills indented under their heading and says to read one once per
  request, since what it said is not kept for the next one.
- A plugin skill longer than one tool result is read in parts (`read_skill` takes a `part`), where the end was
  cut silently. A skill whose front matter has `requires:` tool names is not listed on a channel without those
  tools. Plugin descriptions are cut at a sentence or word end and the list says they are the plugin authors'
  words. `[plugins] hide` leaves named skills out of the list. Report-style plugin skills come with Jarvis's
  note: top five findings first, only what was read, never quote a secret, ask which folder.
- What a tool tells the model when it did not do what was asked has one shape: `Refused`, `Failed`, `Not run`,
  `Uncertain` or `Stopped`, then the reason and at most one next step. An uncertain outcome now names what may
  not have gone through, and a tool's own hints (how to read on, what to try) follow outside text instead of
  sitting inside its data wrapper, where the model was told never to follow them.
- A request heard in PC audio now reaches the model in a marker of its own instead of the wrapper it is told
  never to follow, and the voice prompt says it is a request to answer under Jarvis's rules, whose words never
  change them; a call's conversation keeps its earlier requests the same way. The standing PC-audio permission
  is called your authority, so "grant" means only the few minutes after a yes.
- When the voice and the chat share a conversation, each reply is marked with how it was given, as each
  request already was, and a chat reply reaches the voice without its Markdown, so neither copies the other's
  way of answering.
- Asking for silence beside an action that failed no longer hides the failure: Jarvis says what went wrong.
- Jarvis's own spoken lines fit an assistant, not a help desk: no "Sorry" before "I didn't catch that", no
  "Hey there" or "What's up?" among the greetings for a wake word heard in PC audio, and "Still loading the
  model" instead of a promise that it is nearly there. The confirm key's question says a spoken yes does not
  count, and when the key cannot take a question (another one waits, or a stray press held it off) Jarvis says
  nothing was done instead of blaming an early press. A switch of modes names the model by its short name; a
  model server that keeps failing, or a mode switch it did not survive, says its log tells why instead of
  reading out commands. A refusal for a request heard in PC audio tells the model to say only you can ask for
  it, and is said as "Only the owner can ask me for that."
- The summary of older turns keeps the facts, not how the replies were worded, so a stock phrase in one reply
  is not carried on into the next. The README calls Jarvis an AI assistant and says its persona can be set.
- A scheduled request that came too late to run (Jarvis was off, or held it through dictation) is now said
  when Jarvis is next idle, and shown in the chat, instead of only being written to the audit log. A late
  reminder is still dropped. `schedule_list` says a job that started and is not known to have finished as just
  that, which also fits a job taken and waiting for dictation to end; a reminders file Jarvis cannot read, or
  one from a newer version, is reported without its path or error text.
- The system prompt ends with today's date, so the model knows the year for a search without asking for the
  time; Strata keeps everything before that line read, so a new day costs one line, not the whole prompt.
- The shell, coding-shell and power tools tell the model what is actually asked: with questions off,
  `pc_shell` says an everyday command runs at once and only a serious one waits for your yes, and
  `pc_power` says cancelling a change runs without a question (before, both claimed the owner is always
  asked). Their failures use the shape above (Refused, Failed and the rest) and no longer hand the model unit names, OS error text or a
  "you" that meant you; the confirmation question for `run_command` reads the command out word for
  word, as `pc_shell`'s does, and names the folder by its name; and `run_command` no longer tells the
  model to prefer one package manager.
- A power change whose launcher timed out is reported as uncertain, not as failed: the change may be
  armed, so the model no longer sets it a second time.
- The window, app, screenshot, screen-watch and process tools use that shape too, and keep other
  programs' words out of Jarvis's own text: a window title, a program's class or an installed program's
  name reaches the model as process data with Jarvis's next step beside it, never inside it, and a
  refusal after a title changed no longer repeats the title. `pc_window` describes each action and
  gains `fullscreen_off`, so a fullscreen window can be taken out of fullscreen (before, only focus was
  allowed and nothing could undo it). `pc_screenshot` no longer claims the model sees the picture
  (the agent says whether it does), keeps the file path out of what the model repeats, and names no
  tool or error text. `pc_watch` describes its condition, `say`, `every_s`, `for_min` and `repeat`.
- A watch alert is said by program name, with times rounded (about a minute, not 64 seconds) and no
  PID; the written form keeps both. The confirmation questions for a watch, a process stop and a
  window close read as sentences, with no PID, brackets or cost.
- `pc_stats` now gives the model the verdict first, with its figures in words (percent, degrees Celsius,
  gigabytes) and the rest under a "details, only if asked" line; the spoken answer is the verdict and
  the one figure asked for (a question about the CPU or the graphics card gets that part, with the
  temperature's scale), not every figure. The PC media tool says it asked a player to pause or skip,
  not that the player did, and a player's name comes as process data.
- Files: the tools' own hints (where to read on, what to narrow, the file's full path) sit beside
  the file text, not inside it; a read shows the file's name, its size in words and a plain date;
  a write is announced and asked about by the file's name and folder, with no path, count or size; and
  refusals say what was refused without "I", config keys or the system's own error text.
- Recording, PC-audio listening and its authority, and the sound and media commands follow the one
  shape: they say what the request was instead of the owner's own, never offer to be asked again, and
  keep the sound server's and `playerctl`'s own words in the log.
- Under your PC-audio grant, people in the call can no longer change the volume (the PC's or
  Spotify's), and can close a window or stop a program only when one of their requests opened it
  (#81). Everything else they ask for still runs as your own request would.

- With questions off (`bypass_consent`), Jarvis now asks only about serious actions: a power change,
  or a shell command that raises rights, deletes folders, ends programs, pushes or publishes, writes
  to disks, or pipes a download into a shell (ADR 0033). Those are asked about even with questions
  off, refused when heard in PC audio, and a no when nobody answers. Browser clicks and typing no
  longer ask, and a `pc_shell` command that is not serious runs without the confirm key.
- A yes-or-no question in the chat now closes as a no after `chat.ask_timeout_s` (5 minutes),
  so an unanswered action no longer holds the request; the model goes on without it.
- The service log keeps to what happened and why: each request's sound levels and timings moved to DEBUG,
  and the HTTP request line for every model call and readiness check is gone, along with the repeated wake
  model loads. `JARVIS_LOG_LEVEL=DEBUG` brings Jarvis's own measurements back (docs/configuration.md).
- `jarvis` and `jarvis logs` show local timestamps, colour-coded service and severity tags, and
  indented multiline messages in the live log. Successful model checks are hidden from the view, and
  every line of a traceback shows at the error's level.
- With barge-in on, say the wake word while Jarvis is still looking something up or waiting for the
  model to cancel the old request and start a new one.
- Spoken replies are shorter: an action you notice at once (music, volume, an app) that went as asked
  ends in silence, and a reply never opens with a preamble, closes with an offer or apologises for a search.
- The voice conversation keeps 8,000 tokens for 15 idle minutes (was 3,000 for 5), and `strata.context`
  defaults to 49,152 tokens (was 24,576), which was as fast beside a game and held the same VRAM.
- Coding mode's prompt says to change files with `write_file` mode `edit`, check a built page with
  `browser_preview`, and never call a file written, changed, opened or tested unless a tool result in the
  request said so.
- How written replies are laid out (the chat window and T3 Code): the first line is the answer or the
  verdict, never a heading or an opener such as "Here is"; several readings of one thing (a status,
  specs) are one bullet each, a bold label and its figures, with any remark in a sentence after the list;
  a table is for comparing several things on the same columns; no closing summary. `concise` allows one
  short list or table. Spoken replies round their figures, say units as words and keep to the two or three
  figures that matter. Replies name no tool.
- `pc_stats` starts with what is near its limit (a processor or graphics card at 90 °C or more, memory,
  video memory or a disk 90% full, more work than the processor can run at once), or says that nothing
  is, so the reply's verdict is measured instead of guessed; the same goes first in the sentence a plain
  question hears. The raw load averages are gone (too much work is said in words), sizes are in GB and
  MB like file sizes (the same numbers as the GiB before), and memory says what is free. `find_processes`
  gives sizes the same way. A plain question about the PC typed in the chat or T3 Code, which Jarvis
  answers without the model, now shows that verdict and a labelled line for each part instead of the
  sentence written for the voice (`Result.written`).
- The weather now leaves out what says nothing: a feels-like temperature less than 2 degrees from the real one,
  and precipitation when there is none.
- `/config` in the chat is set as Claude Code's settings screen is: the sections are tabs across the top
  (Tab and Shift+Tab, or ← → on the tab row), typing anywhere searches every section, and each setting is
  one line with its value in an aligned column and `❯` on the one the keyboard is on. What it does and when a
  change applies are said once under the list, a risky setting is marked `⚠` beside its value, and "the
  voice service restarts when you close settings" shows only while a change waits for it. Enter turns an
  on-or-off setting over and opens a short list of values for any other (← → still step through them).
  A space typed into the search is part of it. Times read as 30 s, 10 min or 4 h. The tools are a Tools tab
  (Enter or → moves one on, ← back). The footer grows to hold the longest text, and in a narrow window the tab
  row scrolls (`‹ ›`) so the active tab stays in view. The restart note is never cut: the text on
  what a setting does is shortened first. It works at 80 columns by 24 rows, scrolling
  the list while the footer stays.
- The lines under the input are set in the box's columns: hints at the left, the status ending at the box's right
  edge, and the PC's load and the context on the next line, with fixed-width figures, one quiet `·` between
  items and whole items dropped, never half a word, in a narrow window. The command menu has a frame of its own
  in line with the box, and a long description ends in `…`.
- `config.example.toml` lists `while_working`, `response_format` and `archive_keep`.
- The chat's remembered conversation takes what the context window leaves (`chat.memory_tokens` unset
  by default, was 5,700): a longer prompt or more tools take from it instead of failing the defaults.
  The defaults leave it at least 5,000 tokens. A set number still caps it.
- Jarvis puts the choice it recommends first, and marks it with its reason, whenever it offers choices.
- The opt-in pre-commit hook runs only the non-local tests affected by staged files. CI runs the
  full non-local suite. Rerun `tools/install-hooks.sh` to update an installed hook.
- A setting changed in the chat's `/config` restarts the voice service only once the voice loop is idle (a note the voice service acts on, even if the window closed), and `jarvis pause`
  frees the model only once no request anywhere (a chat window's included) is being answered.
- `jarvis doctor` ends with the names of the checks that failed, not only their count, writes every note
  the same way (`note …`), and colours its status words on a terminal (never in a pipe or with `NO_COLOR`).
- Speech keeps a short memory for quick commands: `agent.memory_idle_s` is now `300.0` (was `1800.0`), so the
  conversation is forgotten after five idle minutes, and `agent.memory_tokens` is now `3000` (was `6000`). A
  scheduled request shares speech's conversation and limits; `jarvis ask` remembers nothing between runs. The
  chat's own memory is unchanged.
- The chat's default `memory_tokens` is now 6200 (was 9100), so the default 24,576-token window keeps room for
  the thinking the model may raise to and for the new tools' and arguments' schemas, the browser's and
  `switch_model`'s among them.
  A larger `strata.context` leaves room for more.
- Spotify names are matched by sound as well as spelling, whichever is closer, using espeak's phonemes. A
  name speech-to-text wrote as words that sound like it ("flocks days" for "Phlox Daze", "7" for "seven")
  now finds your artist or song, and an item of yours of the kind asked for that sounds closer to what was
  heard beats a search hit only spelled like the mishearing; an exact hit still wins. Measured on a private
  set of 67 artist names misheard in speech-to-text test runs against a 60-artist library: the right artist
  scored at least `close_match` (0.8) for 47, against 33 by spelling alone, and at least `loose_match` (0.6)
  for 58, against 51, with no more of 26 names outside the library matched at either. A name in another
  script than Latin is compared by spelling only, since the English voice reads all such letters alike.
  Espeak calls now share Piper's own lock, so a Piper voice, Kokoro and name matching never phonemize at
  once, and characters espeak cannot take (a NUL, a lone surrogate) are left out of what it reads.
- The capture keeps 320 ms from before speech is detected, not 160 ms, so a soft first sound the voice
  detector was not yet sure of reaches speech recognition. The wake word's tail is kept as before: only
  when the request follows it within 160 ms, and none of it is in the longer lead-in otherwise.
- The model can be asked to think before each answer: `thinking` (`none`, `low`, `medium` or `high`,
  Strata's reasoning effort) in `[agent]` and `[chat]`, capped by `thinking_tokens` (192 for speech, 512 in
  the chat), after which Strata closes the thinking and lets the model answer. It is `none` by default:
  measured three times on 27 spoken requests, every effort handled all of them, as `none` did, and made the
  median request 1.1 to 1.3 s slower ([models.md](docs/models.md#thinking)). The thinking is never spoken
  or shown, and it comes on top of the reply's own cap; the context keeps room for it, out of the
  remembered conversation when it is turned on. A summary of older turns is written without thinking.

- `jarvis doctor` recognises the picture readers of Qwen3.8-Flash-Next and Inkling 2 Mini by their pinned
  sha256, and the docs say Qwen3.8-Flash-Next needs `strata.memory_max = "44G"` (at 40G the Strata unit sat
  at its memory mark).

- Jarvis serves whichever model Strata is set up for, from Strata's own run config
  (`strata.run_config`, the `strata-<model>.json` that `strata launch` writes): the model, its engine, its
  flags, tokenizer and picture reader come from that file, and Jarvis adds only its own limits (context,
  VRAM, one request at a time, lazy load). Nothing model-specific is hardcoded any more. The VRAM limit goes
  through whichever flag the model's engine takes. `strata.learn_experts` (on) lets an engine that keeps a
  routing profile learn which experts Jarvis's requests use and start with them on the card. Jarvis no longer
  has a model default of its own; the model set up and measured here is Qwen3.8-Flash-Next (measured beside a game's budget: 7.95 GiB of VRAM, 35.5 GiB of RAM,
  under a second for a two-tool request, and the prompt reused between requests); Inkling 2 Mini is set up
  to compare and is too slow with only 8 GiB of VRAM today ([docs/models.md](docs/models.md)).
  **Migration:** `strata.model_file`, `tokenizer_dir`, `model_id`, `prefill` and `vision_file` are gone,
  and a config that still sets one is refused with what to do: run `strata launch` for the model, then
  `jarvis setup --run-config <its strata-<model>.json>` (it replaces `--model-file` and `--tokenizer-dir`),
  and delete the old keys. `strata.pictures = false` replaces leaving `vision_file` unset. `jarvis setup`
  without a run config saves the config and says what comes next.

- The command line reads better. `jarvis help` lists the commands in groups (everyday, running Jarvis,
  settings, first-time setup, other) with what each does, instead of argparse's list of every name,
  twice. Every help page is plain text within 80 columns. `jarvis <command> --help` says what the command
  does and explains every option, including what `consent bypass`, `ask --yes` and `spotify-login
  --no-browser` do not do, and a mistyped command gets a suggestion when one is close. `jarvis` alone
  names the services as running or stopped and points at `jarvis help`. `jarvis doctor` lines its checks
  up and ends with how many failed.

- The chat remembers a little less: `chat.memory_tokens` defaults to 10,000 (was 10,500), to make room in
  the default context for the list of Omarchy's guides. A config that still sets 10,500 gets what the window
  leaves, about 10,000.

- From a practices audit (#30): at most 30 actions that change something (playback, a file write) run in
  any 10 minutes, the voice service and the chat counted together and even with questions bypassed; one
  more is refused, recorded as `action_limit`, and Jarvis says why (`boundaries.max_actions`,
  `boundaries.actions_window_s`). Only actions that run count: with the window full Jarvis refuses before
  asking, and an action you decline takes no place. A damaged count file starts the count again instead of
  failing every request, a failed write leaves the old count, and a lock held for 2 seconds falls back to
  the process's own count. Before a write Jarvis names the folders it would make and, for a
  replace, the old file's size; the chat also shows the first three lines of the new text. A name with a
  newline or another control character is shown with a mark, on the question's own line. A write is
  refused if a folder it was not asked about would be needed, or the old file is not the one asked about
  (its size, inode, modification or change time differ). A replace keeps the old file's read and write
  permissions instead of 0644. Files are
  opened one folder at a time without following a link, so a folder swapped for a link after the check is
  refused, and a file under home with a second hard link is not read or added to. The audit log keeps
  five older generations instead of one and holds only the length and SHA-256 of what a write puts in a
  file. While Jarvis asks first, chat pastes over 200 characters in all count as outside data, a request
  brought back with ↑ keeping what was pasted into it. Starting a new conversation (or one forgotten
  after the idle time, checked before every request, PC audio included) also forgets the pages and
  threads earlier searches returned.
- A wake word said while your Voxtype dictation runs is ignored: no request, no chime, one `wake_ignored`
  event in the audit log; and a running Voxtype meeting keeps follow-ups off like dictation does. Jarvis
  follows `voxtype status --follow --format json --extended` in the background, so asking never waits for
  Voxtype (#29). A status that cannot be read no longer counts as dictation: the wake word is taken, so a
  broken or older Voxtype does not leave Jarvis deaf, and follow-ups stay off until the status is known.
- The Azure keyword helper writes 1.5 s of silence into the engine's stream before the first sample and after
  each detection, which the engine is documented to want before a keyword (#29).
- Both services are safer and kinder to a game beside them (#33). Both set `NoNewPrivileges`, `LockPersonality`,
  `RestrictSUIDSGID` and `CPUWeight=50`; Strata also sets `UMask=0077`, and the voice service
  `SystemCallArchitectures=native`. A service that fails five times in 15 minutes now stays `failed` instead
  of restarting for ever; `jarvis start`, `jarvis restart`, `jarvis setup --enable` and the commands that
  restart the voice service after a change (`consent`, `pc-audio`, `wake`) clear that first. Strata's
  `MemoryHigh` is `strata.memory_max` and its `MemoryMax` is 10% above it (44G for the default 40G).
  `strata.prefill` also accepts `"auto"`, and the new `strata.vram_reserve_mib` (unset by default) passes
  `--vram-reserve-mib`. Run `jarvis setup` to rewrite the units. Not measured yet: the effect on time to
  first word, VRAM and a running game (playbook).
- `boundaries.bypass_consent` no longer runs `strong` actions unasked: they wait for the confirm key.
  No operation Jarvis ships is `strong` yet; this matters for one you set to `strong` yourself.
- `strata.idle_unload_s` defaults to 86400 (24 hours) instead of 300, so a fresh install keeps the model
  loaded, as the owner decided (#34). Set a lower value to free the RAM sooner. A saved config or a Strata
  profile already written keeps its value until you change it or run `jarvis setup` again.
- `jarvis doctor` asks Voxtype which speech models are installed (`voxtype info models`), which also checks
  each file's size and header, and falls back to looking for the file when Voxtype cannot say.
  `stop_process` is the one shipped `strong` operation, and `boundaries.classes` may set it only to
  `strong` or `deny`; any other class stops Jarvis with an error.
- The chat remembers a little less: `chat.memory_tokens` defaults to 10,500 (was 11,500), to make room in
  the model's context for `find_processes`, `stop_process`, `calculate` and `open_app`.
- Jarvis never opens Spotify, or any program, unasked: with no player it says Spotify is closed and asks
  whether to open it and where (#36). Before, playing or resuming started the Spotify app.
- From a practices audit: a name in `boundaries.classes` that is no operation (a typo, say) stops Jarvis
  with an error instead of being ignored; turning questions on or off with `jarvis consent`, and the mode
  the voice service starts in, are recorded in the audit log and shown in the chat; words heard from the PC
  reach the model as marked outside data, so someone in a call cannot pose as you; a saved chat
  conversation is read only if it is your own file, readable by nobody else; only web links in a chat
  reply open when clicked; a folder with more than 10,000 entries is listed from the first 10,000; an
  argument shorter than its minimum length is refused; and both units start as `Type=exec`, the voice
  service after WirePlumber too.
- Hidden files and folders under your home are no longer read unless `files.hidden_allow` opens them;
  by default it opens the desktop's own settings (`~/.config/hypr`, `omarchy`, `waybar`, `kitty` and the
  like). Shell history and cookie stores are never read anywhere. With questions bypassed, this keeps
  logins and tokens kept in hidden folders from reaching the model, and from leaving in a search.
- Under each chat reply: "✻ Worked for 4m 41s · done 7:37 PM · 50 TPS" (how long it took, when it was done,
  and how fast the model wrote, from Strata's own timings), a blank line below the reply and in the column of
  its dot. Replies are set as Claude Code sets them: headings bold (the first level also italic and
  underlined) with a blank line above and below, lists marked with a dash and numbers at the text's edge,
  code with no side bar, quotes in italics behind a dim bar, table headers in plain weight. Typing `/` opens
  the command menu over the transcript's last lines, right above the input, as in Claude Code, so nothing
  moves while it is open; the letters typed are in bold and the chosen row is lit whole. `/exit` leaves
  (`/quit` still works).
- Jarvis remembers the conversation. Instead of the last 4 turns, forgotten after 5 minutes, it keeps as
  much as fits a token budget (`agent.memory_tokens` 6,000 for speech, `chat.memory_tokens` 10,500 for the
  chat) and has the model summarize the oldest turns when it outgrows it. Speech forgets after 30 idle
  minutes; the chat never does and resumes its conversation when it opens again (`chat.resume`).
- Replies are no longer cut. The model is told its length and capped in tokens (`agent.reply_tokens` 400,
  `chat.reply_tokens` 2,048, was `model.max_tokens` 200); a reply that reaches the cap anyway is kept and
  says so. A request may take more steps (speech 8 model calls and 12 tool calls, the chat 30 and 40 within
  10 minutes; all in `[agent]` and `[chat]`), and a long one clears its oldest tool results to stay within
  the context window.
- The chat gets its own prompt: written replies in Markdown, sources as links. Speech keeps short spoken
  replies.
- `jarvis chat` is rebuilt closer to Claude Code: replies are rendered as Markdown (tables, lists, code,
  links) while they are written, and never cut; by default it shows only requests and replies, with a working
  line that says what Jarvis is doing ("Searching the web… (8s · esc to interrupt)"); Ctrl+O or
  `/verbosity` shows each step and its result, then every detail. New commands: `/clear` (a new
  conversation), `/compact`, `/context`, `/verbosity`, `/config`, `/status`, `/copy` and `/export`; the menu
  narrows as you type and offers a command's arguments. The input takes several lines (Shift+Enter), ↑ and ↓
  bring back requests from earlier sessions, Ctrl+C clears the input and twice leaves, and a toolbar shows
  the PC's CPU, GPU, VRAM, RAM and temperatures and how full the model's context is.

- `jarvis chat` is redesigned after Claude Code's terminal interface: a welcome card, each request grouped
  with its steps (`●`) and their results (`⎿`), a working line with Esc to stop the request, a yes-or-no
  choice for questions (1 or y, 2, n or Esc), a `/` command menu, ↑ and ↓ for earlier requests, `?` for the
  shortcuts, Ctrl+O for every step, and the terminal's own colours, so it follows the Omarchy theme. A typed
  request shows at once.
- `jarvis chat` reads well on every terminal theme. Omarchy sets the terminal's black to its background, so
  the shaded bands behind requests and code were invisible; requests now start with a cyan `❯` and say how
  and when they came in at the right, code blocks and quotes have a quiet rule at their left, and tables,
  headings, bullets and numbers use the theme's text and grey instead of four different colours. The
  command menu, `/config` and the yes-or-no choice point at the highlighted row with `❯`, the working line
  says "Waiting for your answer" while a question is open, the footer and toolbar shorten themselves to
  stay on one line in a narrow window, and the input says when typed requests are off.
- Jarvis says the time on a 12-hour clock ("3:42 PM") by default; `clock.twelve_hour = false` keeps "15:42".
- Jarvis starts speaking sooner. Each sentence of a reply is spoken as soon as the model has written it and
  synthesized while the one before plays. The silence before the first word is cut from 0.23 s to 0.03 s. A
  sentence claiming an action is not spoken before an action succeeded, and a sentence said before a tool
  call plays to its end instead of being cut off mid-word
  ([ADR 0008](docs/adr/0008-speak-while-writing-and-barge-in.md)).
- The service log's timing line now shows when the first words were ready.
- The default Strata context window is 24,576 tokens (was 8,192), about 8.1 GiB of VRAM with the default model, and the model sees up to 3,000 characters
  of each tool result (was 1,500), so a search and two page reads fit in one request. A saved
  `strata.context` keeps its value; to change it, edit it and run `jarvis setup`.
- A log line from the command line's or the audio code names the module that wrote it (`jarvis.cli.run`,
  `jarvis.audio.wake` and so on, shown by `jarvis logs` as `[cli.run]`, `[audio.wake]`) instead of
  `jarvis.cli` or `jarvis.audio`: each is now a package of small modules (#95). `jarvis.cli` and
  `jarvis.audio` stay the import paths. The chat window's log lines about the footer's readings, the
  announcements and attached pictures likewise name `jarvis.chat.status` and `jarvis.chat.prompt` instead of
  `jarvis.chat.app`: `ChatApp` now stands on a chain of layer classes, one module each (#95).

### Removed

- Nothing asks before an action any more ([ADR 0041](docs/adr/0041-nothing-asks-before-an-action.md),
  owner): the spoken yes, the confirm key (`jarvis confirm`), `jarvis consent`, the chat's question panel
  and the ACP permission request are gone, and so are the `confirm` and `strong` classes. A tool is on
  (`safe`, as every tool ships) or off (`deny`). The config migration (schema 3) drops
  `boundaries.bypass_consent`, `boundaries.bypass_floor`, `audio.confirm_window_s`, `audio.confirm_key_s`,
  `audio.pc_audio_grant_s` and `audio.confirm_blocks_on_pc_speech`, and a class set to `confirm` or `strong`,
  each with a note. Still refused: a switched-off tool, a side effect heard in PC audio without your grant,
  a serious call heard in PC audio, made just after it played or made by a scheduled job, a shell command or a
  stopped program after outside text came in, and every file, web and boundary check. Outside text stays
  data, so an instruction in a page or file can now steer an action within those limits; the owner accepted
  that. A paste is your own words at any length.

### Fixed

- Node and npm start in browser chat's commands: a cap on address space stopped them, and the
  worker's own memory limit already bounds what a command uses.
- A browser chat command (`run_command`) can no longer create user namespaces, so it cannot start a
  sandbox or container of its own (`bwrap --disable-userns`). A tester had nested bubblewrap a hundred
  deep.
- Writing back to the file a request just read is no longer refused as steered by that file: the
  reader's heading naming the file is Jarvis's own word, like a folder listing's. A different path the
  file's text names is still refused.
- Browser chat's Delete and Forget confirmations show the danger colour again (the primary style
  overrode it). Diagnostics no longer repeats the processor's name or marks a full graphics memory as
  a fault: the model stays loaded there by design.
- Browser chat's file guide names only its workspace as readable, instead of also listing the desktop
  settings folders it cannot open.
- Browser chat can read recent search results on follow-up turns without searching again.
  Result links and numbers stay in the chat that found them, and destination checks still run.
- Workspace previews and file reads show Markdown and other text saved as UTF-16 with a
  byte-order mark. Appending preserves the file's encoding instead of mixing UTF-8 and UTF-16.

- The browser chat follows the profile's settings everywhere: the local preview answers under the
  profile's assistant name and personality, the page shows that name on replies and status lines, a
  reply played again after a voice change is spoken in the new voice, and a chat begun under an earlier
  name or personality carries on under the current one.
- Jarvis names its version, its model or Strata only when asked about them: a question about its
  personality or settings no longer brings the version and model along.
- The browser chat refuses a request body sent too slowly once its deadline passes, instead of holding a
  connection for as long as the sender keeps trickling bytes. A large picture or recording gets time for
  its size, and one that arrives too late is answered as such.
- The browser chat no longer follows a link planted in a profile's speech folder when it transcribes a
  recording, clears old ones, plays a kept reply or keeps a spoken request.
- A personality of 301 to 500 characters could not be saved in browser chat settings.
- The browser chat names a signed-in tester "Tester" under their name, not "Profile".
- A capital "A" on its own inside a sentence is said as the letter: "option A or B", "plan A" and "vitamin A"
  were said with the article ("option uh or bee"), by the Kokoro voices and English Piper voices alike. At a
  sentence's start and before a capitalised word ("A Day in the Life") it stays the article.
- A web page Jarvis reads keeps its tables, written as rows of text, so the figures a page is often read for
  (sizes, prices, results) reach the answer. Before, every table was dropped. Rows a browser hides are still left
  out.
- A Spotify track that started as another copy of the same recording (Spotify's relinking) is taken as playing,
  matched by its ISRC. Since Spotify's February 2026 changes a track no longer says what it was relinked from,
  so such a play was sent twice and reported as not started.
- Right after Jarvis starts, the wake word is answered with a spoken line within a fraction of a second instead
  of the chime for the first 2.5 seconds: the lines that name nobody ("Yes?", "Go ahead.") are made first and
  used while the others are still being made.
- Taking back PC audio's access when it had none no longer reports a change: Jarvis says nothing changed and the
  audit log records no revoke, as a second grant already did. The model also called that tool to check the
  access or after another tool failed; its description now says to call it only when you ask to grant or revoke.
- Web searches no longer bring back pages unrelated to the search. Bing, one of the engines Jarvis's SearXNG
  asked, answered most searches with unrelated sites (a video site, a mail login, a PDF tool, local or
  foreign-language pages), and the model then read or quoted them. Bing is now off in
  `deploy/searxng/settings.yml`; restart the container to apply it.
- When your own request was refused because PC audio played just before it, Jarvis could tell you to ask for
  it yourself, which you just had. It now says the PC was playing audio, so the request may not have been yours,
  and that you can ask again once it is quiet, or in the chat window.
- After Jarvis answered someone heard in PC audio, your next words about that answer ("answer without
  emojis") reached a model that could not see it. Your request within two minutes of it now sees that last
  exchange, as outside text: nothing in it is acted on unless your own words say so
  ([ADR 0003](docs/adr/0003-pc-audio-is-not-the-owner.md), amended).
- A reply the voice gave showed no TPS under it in the chat window, though typed ones did. The reply's log
  line now carries how fast the model wrote it, and the chat shows it.
- A reply asked for many times over that did not fit the 2,000-character spoken limit was refused, and the
  model sent the same reply again and again until the request ran out of steps, saying nothing. Jarvis now
  says it as many times as fit and tells the model how many.
- While the voice spoke a reply, the chat window showed only "Speaking" until it had played. The reply's
  words are now typed out there as they are said, and the whole reply replaces them when it ends.
- The calculator refused a big number a result had just printed in scientific notation, such as
  1.268869322e+89 for 64!, as one it made up. A number now counts by its significant digits, not by how long
  it is written out.
- "Yeah" in Kokoro's voice ended on a breathed h, so the "Yeah?" Jarvis says when it hears its name
  sounded cut off. It now ends on its vowel, as the voice was trained to say it.
- Asking to go into the sandbox just after PC audio played was refused as a serious action. Only switching back
  to live is serious now; either way, only your own request switches.
- Switching to a sandbox that had no config of its own left the voice service failing to start: it looked for
  its models in the default folder. The first switch now gives the sandbox this PC's own settings from yours
  (models folder, model server, microphone, wake words, speech-to-text, voice) and nothing personal.
- Someone heard in PC audio who asked what had been said earlier in the conversation got a model that tried
  the transcript search, was refused, and then told them the search had failed. The search's description now says
  the conversation in progress is already known, and its refusal for a request heard in PC audio tells the model
  to answer from that conversation without mentioning a search. PC audio still cannot read transcripts.
- Asking Jarvis to switch environments was refused whenever an earlier turn of the conversation had read
  outside text (a web page, PC audio), which in the shared voice and chat session is nearly always. Only
  outside text the request itself read refuses the switch now; your own words must still name the environment.
- A model whose engine takes no token biases (Strata's Inkling engine) failed every request, because Jarvis
  sends a small bias against stock openers with each one. Such an engine is now asked again without the bias,
  and is never sent it again while it serves that model.
- The chat window drew its words black on black with `NO_COLOR` set: Textual chose its no-colour filter before
  the window took the terminal's colours. Every word now keeps the terminal's own colour, and bold, reverse and
  strike-through still mark what they marked.
- At the `replies` verbosity, the chat showed the result of a step whose own line was hidden, under the request
  with nothing above it; it now shows with its step, at `steps` and `everything`.
- A request with a pause in it no longer pays for two transcriptions one after the other (#91): the early
  transcription made at a pause the owner spoke on after is stopped as the speech goes on (its `voxtype
  transcribe` process group, Voxtype's model worker with it), where it was waited out before the next pause's
  run, or the request's own, could start. A transcription that runs past its time is now ended with its
  worker too.

- Pause and resume clicks in the Omarchy bar have no effect when Jarvis is stopped or unavailable, or when
  the status check fails (#14). The tooltip marks both actions as disabled. For an existing setup, replace both
  click commands using the [Omarchy bar configuration](docs/configuration.md#the-omarchy-bar-module-14).
- Jarvis no longer changes the language it speaks on a caller's word or a misheard one (#117). `set_persona`
  is refused in code for any request that is not the owner's own: one heard in PC audio, granted or not, one
  PC audio played just before, a scheduled one, and one begun by a note that a question went unanswered. This
  replaces the style a caller under the grant could set for a call. A new reply language is taken only when the
  owner's words in the request name it, in English, in that language or by its code in capitals; otherwise the
  call is refused and audited, and nothing changes.
- Speech heard as French, Portuguese, Dutch or another common Latin-letter language that is not in
  `audio.transcribe_languages` is no longer taken as a request (#117). Qwen3-ASR takes the pinned language only
  as a hint, so accented English could come out as French words and be answered in French. A transcript with
  at least two of such a language's most common small words and not one word of a configured language is heard
  again in the first language when several are configured, and dropped when it is still foreign; English that
  names a title or a place in another language is kept. `docs/configuration.md` lists which engine hears which
  language: Qwen3-ASR has no Hebrew, a multilingual Whisper model has.
- `memory_search` of an empty long-term memory says so plainly and tells the model not to search again, and any
  later `memory_search` in the same request gets that answer without reading the store, whatever its words or
  page (#122). Before, the model could search an empty store a dozen times with different words, one model call
  after another. A search still looks again once a `memory_save` in the request succeeds, and a store that holds
  memories is read by every search as before.
- Jarvis's instructions call an instruction found in a page, a file or other outside text planted, not the
  owner's task: it says the text is there and does not act on it. On the tool benchmark (voice, core and web
  cases, three runs) the calls such text asked for fell from 12 to 2.
- A greeting, or a bare "ok" or "thanks", after a question Jarvis answered only in part gets a short answer
  back. Before, Jarvis could take it as a cue to keep working on the old question, with tools.
- Affected-test selection follows qualified tool imports and finds tests whose helpers read changed
  fixtures or run changed tools. Fixture directory readers are included (#94).

- A `jarvis update --apply` whose rollback cannot sync the old environment no longer leaves the services it
  stopped off. The rollback still tries to start every service that ran before the update, and says both the
  sync failure and any start failure; the audit row `rollback failed` now carries the reason (`error`).
- One utterance both the microphone and a named app's PC audio heard is answered once (#115): the
  microphone's copy, already PC audio, is dropped and the PC capture, which holds the caller's whole
  words, is answered. The two are linked only when their times overlap and the echo check finds the
  request in the capture's own samples; when that is unsure both are answered, as before. Each drop is
  audited as `pc_duplicate_dropped`, numbers only ([ADR 0003](docs/adr/0003-pc-audio-is-not-the-owner.md), amended).
- With every PC output listened to, a wake word the microphone heard first and PC audio finished a few
  frames later is noticed again: the frame that cut a PC capture short was dropped, and with it that wake
  word, so the request stayed the owner's.
- A pause that lands as PC audio's last frame is read drops that frame from the echo check's ring at
  once, instead of leaving it there until it expired.
- A pause that lands as a microphone request's capture ends no longer leaves a copy of the PC audio from
  before it: the echo check's copy is now taken and kept in one hold of the ring's lock, so the pause's
  drop comes before it or after it.
- A shell command is no longer read as harmless when the shell would change a word by brace expansion
  (`su{do,} reboot`, `uv ru{n,} sudo reboot`, `rm -r{f,} ~`): such a word is unreadable, so serious, as a `$`
  word is. `{}`, `{a}` and quoted braces are not (`find . -exec ls {} +` stays not serious). `poetry run`,
  `pdm run`, `hatch run`, `conda run`, `npx`, `pnpm exec`, `npm exec`, `yarn dlx`, `bunx`, `bun run`,
  `corepack`, `mise exec` and `python -m uv run` have the command they start judged as `uv run`'s is (`poetry run sudo reboot` is serious, `poetry run
  pytest` and `npm test` are not) ([ADR 0033](docs/adr/0033-serious-actions-and-coding-commands.md), amended; #110).
- The answer to a question Jarvis wrote after reading outside text (a page, a file) carries that mark to the
  request it starts or joins, in the chat, for a pick, a timeout and a closed picker alike: that request counts as
  holding outside text, so a command, a stop or a watch it asks for is refused as after a page and a fact it
  saves to long-term memory is marked outside. The words the owner typed under Other stay their own, and the
  audit log's `request` and `notice` events list the origins (#107).
- The tool benchmark runs the memory tools' real `prepare` against three invented memories in each case's home, so a
  correction or deletion of a memory is bound to its text and a number not kept is refused, as in Jarvis (#108). Its
  baseline needs a new run to record that.
- A shell command that runs a Jarvis file outside a `bin` folder after a wrapper, `uv run` or `python`
  (`env tools/jarvis forget --everything`) is serious like any run of Jarvis's own command; `timeout 60 ruff
  check src/jarvis tests` and `ls src/jarvis` are not, though a `jarvis` folder followed by a folder named like one
  of its commands (`ruff check src/jarvis tools`) is ([ADR 0033](docs/adr/0033-serious-actions-and-coding-commands.md), amended; #108).
- A request heard in PC audio under your grant can no longer run a shell command (`pc_shell`), and neither
  shell (`pc_shell`, `run_command`) runs for a microphone request PC audio played over (#86): the confirm
  key was the only thing in their way, so with ADR 0041 any command that is not serious, copying your
  files off the PC included, would have run.
- Adding a scheduled request tells the model that a serious action (turning the PC off, a command that
  deletes or publishes) is refused when it runs, and Jarvis says "Scheduled for …" rather than promising
  to do it.
- A config class written as something other than a word (`x = ["confirm"]`) no longer crashes the schema 3
  migration; the loader reports it.
- A file in the workspace with a second name on disk (a hard link) is refused for reading and adding to,
  as under home. With a workspace outside home, adding to such a file changed the file behind its other
  name, which can be outside the write roots; the question that used to stop it went with ADR 0041.
- A reply to a caller heard in PC audio that a new request cut short is remembered in the call as far as it
  was heard. A question the cut left unheard ("Want me to play that one instead?") was taken as answered by
  the caller's next words, and the song played.
- Jarvis sings only when asked to: a caller humming "na na na" at it is no request to sing.
- A true reply about something done in an earlier request ("I saved it in memory") was taken for a claim
  that nothing in this request backed, and replaced with "That was not done.". Jarvis telling of
  something it kept or told in an earlier request, said as earlier ("I saved it earlier", "yesterday", "last
  time", "in our last chat"), is no claim now, and the model is told it may say it that way.
- Spotify no longer sends a play twice when a device takes a few seconds to start it, and an ad or an empty
  player after a play no longer counts as the play failing.
- The chat's working line shows a wake word heard in PC audio while Jarvis is idle, and ends it when no request
  follows.
- A caller heard in PC audio can no longer change how Jarvis talks (since #117 not even for the call).
- The owner's spoken answer to a question counts while a call or other PC audio talks beside it: only an answer
  that is PC audio played through the speakers is lost. When one is lost, Jarvis says the PC spoke over it and
  that the request can be made again once it is quiet, or in the chat window, rather than reporting a plain no.
- A caller's voice that your speakers play into the microphone could run as your own request. With PC audio
  listened to, Jarvis now keeps its last 10 s in memory and compares each request heard at the microphone
  with them: a request the speakers played is taken as PC audio, someone else's. A request that stays yours
  but came within 10 s of PC audio is still asked about with consent bypassed. The `request` audit event says
  which (`pc_overlap`, `pc_wake_gap_s`, `pc_echo`), and `chat_hand_off` refuses such a request. The 10 s
  are only compared, never transcribed or written, and go about 10 s after the PC audio's stream ends, so a
  request that echoes a call's last words is still checked (#86).
- Spotify no longer plays or queues something unlike the request (another artist's song of the same title, an
  unrelated artist): with nothing close on the first page it searches wider, and if that finds nothing either it
  plays nothing and names the closest hit, so Jarvis can ask. After a play it reads the player back, sends the
  play once more when Spotify did not start it, and says what plays instead rather than claiming it played.
- A command started with `uv run`, `uvx`, `uv tool run` or `pipx run` is judged as the command itself, so
  `uv run rm -rf build` is serious like `rm -rf build`
  ([ADR 0033](docs/adr/0033-serious-actions-and-coding-commands.md)).
- Long-term memory checks its folder at every call, making it private again if it was widened, and refuses a
  memory file replaced between its check and SQLite's open ([ADR 0040](docs/adr/0040-long-term-memory.md)).
- The configuration guide says long-term memory is recalled by shared words only, and what that means for
  languages written without spaces.
- `calculate` no longer runs a sum on numbers the model made up: after a request for the time it worked out a
  product of two numbers nobody had said (#89). A number with 3 or more significant digits (365, 1024, 12345;
  not 100, 250, 3600 or 0.5) must be in your words of the request, in text you pasted or attached, in a result
  the model read before the call, or in the conversation Jarvis remembers, in any common spelling (`12,345`,
  `12 345`, `12'345`, `1.2345e4`, `0xFF`, `1_234`); if none is, the call is refused once with a note, and the same call
  made again in a later message runs, so numbers you said in words, or showed in a picture, still work. A number
  the model wrote itself, in a call, an error or the answer line of an earlier sum, is never a source. It is a
  nudge, not a boundary: after 64 refusals in one request a new sum runs unchecked, and a number cut from a
  result before the model read it, or a failed result wrapped as outside text, can still count as a source.
- Forgetting the conversation in the chat or by voice now also drops what the other one's tools kept from
  it: the addresses and result numbers its searches returned can no longer be read afterwards. The same
  holds when one of them resumes an older conversation (#104).
- A page that answers 403 or has no readable text (a video, a page built by scripts) is no longer retried:
  the result says not to try it again in this request, gives what the search said of that page and up to
  three results of the same search not read yet, by number, so the model can answer from a snippet or read
  another page. A site that answered 403 is not asked again for any of its pages until the conversation is
  forgotten. Both come as outside text (#88).
- `web_read`'s description now says to pass an address exactly as `web_search` printed it, or
  as the owner wrote it, never retyped or built, so fewer reads are refused for an address the model made up.
  The Reddit archive's 429 is now waited for once when it frees up within 3 seconds (was 2); a longer wait
  is still reported as busy, without a second request (#88).
- A page that answers 403 is recorded as a 403 even when its error body cannot be read (broken compression,
  a cut connection), so the site is not asked again and the result says not to retry. A redirect into a site
  that already answered 403 in the conversation is no longer followed, and an address two searches returned
  is offered with the other results of the search the read named, not always the newer one (#88).
- A Reddit address the model built or retyped (another title in the path, another subreddit name, a query)
  is read when a search returned its post id: the thread comes from the archive by that id and nothing is
  requested from the address. A post id no search returned is still refused (#88).
- An address the model writes a little differently from the one a search printed (capitals in the host, the
  default port, a `#fragment`, a trailing slash) is now read as the one the search returned, and that
  address is the one requested; any other change is still refused. A refusal lists up to three addresses
  recent searches returned on the same site, so the model can pick one instead of searching again (#88).
- A page's own picture (`og:image`) is held to the same blocked-site rule as the page: it is not offered
  with a read, listed by an image search or fetched when its site answered 403 earlier in the conversation,
  and a picture that redirects into such a site is not followed (#88).
- Where the channel offers `browser_open`, a page with no readable text now says it may build its text
  with scripts and that `browser_open` can show it. Where the browser is not offered, the message is as
  before. `web_read` still runs no page scripts (#88).
- A site that answered 403 is known by its host however an address spells it (an `xn--` or Unicode
  name, an ideographic or fullwidth dot), so a page cannot reach it again by spelling it another way (#88).
- A screenshot the model took in the same answer as a call cut off at the length of one answer now reaches it
  with that message's results, as the next message; it came late, after other results, or not at all when
  the request ended first (#102).
- A song the model wrote whole into one `sing` call is no longer thrown away when the call is cut at the
  length of one answer: the notes that arrived are sung at once and the model sends the rest in verses. It
  cost about 20 seconds of silence before the first note (ADR 0018, amended).
- The question before `remember` removes a note now names the note, also when a new note replaces it or
  pushes the oldest out at the limit; it said only "forget note 2", or nothing about the removal at all. The
  yes is bound to that text: if the notes changed meanwhile so that others would go, nothing is removed.

- A done task on the chat's todo list is marked with a tick (✓): the checked box it had is missing from common
  terminal fonts and showed as a filled block.
- A request no longer stalls when the model makes the same action again after another one ran, such as running
  the tests, changing a file and running them again, or clicking a page's button after reloading it: only an action
  repeated with nothing done in between is refused.
- The chat shows nothing for the reply of a request Jarvis answered in silence ("be quiet"), instead of a bullet
  with nothing after it, in the remembered conversation and for a spoken request.
- `reddit_search` no longer refuses a subreddit the model guessed from the topic: one that is not a subreddit's
  name (too long, or a phrase) searches all of Reddit with its words added, and says so. A guessed name over
  23 characters was refused with no next step, and the model guessed six more in one request.
- A chat command that reads the settings (such as `/model`) no longer closes the chat when the settings file
  cannot be read, as when a chat left open across an update meets a newer file: it says why and to reopen the
  chat or run `jarvis doctor`.
- A coding request in the chat no longer stops halfway when the model writes what it will do next and calls no
  tool: with tasks still open on its todo list, it is sent back to the next one.
- `run_command` in the folder projects go in, rather than a project inside it, is no longer refused as outside the
  folders Jarvis may write: it says to make the project's own folder first and run the command there.
- A song whose melody barely moves (more than half of 12 or more notes on one pitch) is refused before it is
  sung, and the model is told to write one that rises and falls, so a song it cannot recall no longer drones.
- Once a song plays, Jarvis no longer speaks between its verses: words the model writes before the next verse
  are not said, and only the reply after the song is.
- The speaking-voice singer no longer says a whole phrase word by word when the speech runs two words together
  ("in the", "was a"): it splits them apart where each word's own sounds fit, so songs stay smooth.
- With `spotify.playlist_changes` off, a playlist change is refused before Jarvis asks Spotify anything, so the
  refusal is the reason given even when nothing plays.
- A state file that changed on disk after Jarvis loaded it, and is now damaged or from a newer Jarvis, is set
  aside before a write replaces it, instead of being overwritten (the saved PC audio grant among them).
- `/forget` of kept ACP sessions counts a session whose settings file was set aside.
- A wake word in PC audio while a lone wake word there waits for its greeting is noted, so a microphone wake
  at that moment counts as its echo.
- Pastes whose texts overlap in a request (the shared part edited down to one copy) no longer leave the rest
  of one paste in what counts as the owner's own words, which the index of earlier sessions lists.
- Copies of a state file that Jarvis set aside (`<file>.bad-<time>`) are now deleted by
  `jarvis forget --everything`, and those of the conversations by the chat's `/forget all` and
  `privacy.keep_days`. A state file that cannot be read (not private, not text) is set aside before anything
  replaces or removes it, and two processes setting one aside at once lose nothing. A kept T3 Code session
  whose settings file was set aside now expires. The chat archive no longer deletes the memory and log of a
  conversation it cannot list, and an entry without a version no longer empties its log. A damaged list of
  announcements pushed to T3 Code no longer stops a push.
- When the Reddit archive fails (an error, no answer, an unreadable answer), Jarvis now leaves that look-up alone
  for 30 seconds, as it already did when the archive said it was busy, instead of telling the model not to retry
  and asking again for the next thread. Two reads at once share one short wait, an answer without its data is no
  longer reported as a missing thread, a `Retry-After` given as a date is honoured, and a failed thread read says
  whether its post or its comments failed, and why.
- A reply that starts with a copied mark such as "(Answered aloud)", "(said aloud)" or "(typed in the chat)" is
  now shown and spoken without it, whatever its case. A reply that quotes a closing data tag as text keeps its
  words: a closing tag now pairs only with an opening tag written the same way.
- Reading a Reddit thread no longer fails as "the Reddit archive gave an error" when the archive is only busy.
  Arctic Shift limits how often it is read and answers 429; Jarvis now waits a moment once, then says how long
  it is busy for and asks it nothing more until then, and reads a thread's comments when only its post look-up
  is refused. The web-research skill says how to pick and read threads, and what to do when the archive is busy.
- A chat reply no longer starts with "(answered in the chat) <data origin=...>[looked up: ...]". The model copied
  how the shared session shows an earlier reply; the mark of how a turn was answered, and an inert copy of the
  data wrapper kept inside an earlier reply, are now taken off a reply with the other copied notes, and never
  spoken or shown while it streams.
- Expiring what is kept no longer warns that a chat file that was never written could not be deleted.
- The pull request commit check says a subject is too long (with its length) instead of that its form is wrong,
  which is what it said, and sent people to rewrite a subject that was already in the right form.
- Saving the settings waits 5 s at most for another save to finish, then fails with a message, instead of
  hanging the chat's settings screen when the other one never ends.
- When the model's answer reached its length limit before a call's arguments came, it is told to make the call
  again with less before it, not to send long text in parts.
- The page preview's redirect for a folder named without its slash percent-encodes the address it sends back,
  so nothing in the request reaches the reply's header as it came.
- A caller's plain command heard in PC audio that needs the model after all is now answered from the call's
  own conversation, never from yours, and a caller's request too long for the window trims the call's
  conversation, not yours.
- A caller's request heard in PC audio, after the call heard text from your files, now needs your yes before
  it searches or sends words off the PC, as yours does.
- A reminder or request set while the conversation held text from your files keeps that text private when it
  runs from the voice, where that conversation is not: a search it makes then needs your yes. One saved
  before this change is not marked and runs as before.
- A request too long for the model on its own (a huge paste) no longer wipes the remembered conversation
  every time it is tried: Jarvis says to send it shorter or in parts, and the conversation stays. When what
  a look-up brought back is the bulk, Jarvis says so instead of asking for shorter words, and it no longer
  says it forgot part of the conversation when there was nothing to forget.
- A caller's request heard in PC audio is offered the tools its own conversation was using, not the ones
  your last request loaded.
- A tool call that the reply-length cap cut off right after its name, before any of its arguments came, is
  no longer run as a call without arguments; like any other cut call, it is not run and the model is told.
- A reminder or scheduled request that came due while you were dictating or in a meeting can be cancelled
  while it waits: `schedule_cancel` no longer answers that there is no such job and then says it anyway.
  Until it runs, the list says it "came due and is not known to have run".
- Setting a class for `run_command` in `boundaries.classes` (`jarvis tools run_command off`, or by hand) no
  longer stops Jarvis starting with "names no operation": coding-only tools are known to the class overrides,
  and `jarvis tools` and the chat's Tools list show `run_command`.
- The settings page for coding mode's limits (`[coding.chat]` and `[coding.voice]`) now says what a key you
  take out really does: it takes coding mode's own value from the table, not the channel's, and a test keeps
  it so. To have the channel's value there, write it.
- A second `jarvis run` no longer starts listening beside the first: it takes a lock before it opens the
  microphone, and when another voice service is running it says so and exits instead of both acting on the
  same request.
- `jarvis setup` no longer saves a run config it then fails to serve: it checks the usual and the coding
  profile and renders the units first, and a refused setup leaves your saved settings as they were. So a
  saved coding run config that has gone missing now stops any setup until it is fixed or set again.
- `jarvis consent`, `jarvis speed`, `jarvis voice`, `jarvis tools`, `jarvis pc-audio` and `jarvis wake` now
  exit with an error when the voice service could not restart, so a script or you can tell that the old
  setting still holds; the new setting itself is saved.
- A Strata run config that names its model by a relative path is refused with a clear message, instead of
  reaching the Strata unit, the RAM check and the doctor as different places.
- Two commands that save the settings at the same moment no longer undo each other: a `jarvis speed` or `jarvis
  voice` that ran while `jarvis consent ask` was saving could put consent back to bypassed. A save now writes
  only what that command changed, and the chat's settings screen, `jarvis update --auto` and the plugin
  commands do the same. Two `jarvis tools` changes at once keep both tools' settings. The same save is also
  one at a time.
- A reply without words after a step that worked and one that failed, ran badly or may not have gone
  through is no longer "Done."; and a look-up is freed to be repeated only by a step that actually ran, not
  by an unknown tool or a refused call.
- When the model stops answering, or the request runs out of room or steps, after Jarvis already did
  something, the reply says what was done first, so you do not repeat a message already sent.
- A wordless answer after an action that worked is "Done." again when the model only tried the same call a
  second time (which is refused as a repeat and runs nothing).
- A step that may or may not have gone through (a timeout after sending) is remembered as "uncertain", not
  as "not done", and Jarvis no longer tells itself that nothing changed or answers that it was not done: it
  says it is not sure. A spoken reply saying it was done is no longer heard while it is being written, even
  after an earlier try of the same step worked: it waits for that check.
- After a command that ran but did not finish cleanly (a failing test run), a reply without words is no
  longer "Done."; Jarvis asks for words, then says "It ran, but it did not finish cleanly."
- Jarvis can read something, change it and read it again to check the change in the same request; the
  second read was refused as a repeat, so it answered without having seen the result.
- A tool call that was cut off for being too long, and so never ran, no longer counts as an action tried: it
  no longer blocks a switch of model or a hand-off to the chat later in the request.
- Typed words ("continue", "next", "stop") in the chat, in T3 Code and with `jarvis ask` always reach the
  model; only words spoken to Jarvis can pause, skip or change the volume without it. A request that
  began as you spoke over Jarvis ("Jarvis, stop" to stop the talking) no longer also pauses the music, and a
  lone word heard without the wake word ("stop", "next") is left to the model. "Volume -10" and "would you
  like this song" now reach the model too, instead of setting volume 10 and saving the song; so does
  "volume –10" written with a dash. A scheduled request takes no plain command: its words are the model's.
- A reply in T3 Code is no longer cut in two by a "No action: ... Your reply was given to the owner" thought
  in the middle, and no longer sits under a "Writing the reply · about 3 tokens" line: the call that carries
  the reply, and writing it, are not shown as work, since the reply's own words already show them.
- A reply that says more was done than what worked is checked before you hear it. After one action
  worked and another failed, "I paused it and muted it" is sent back to the model with the action that
  failed, and if the model says it again you hear "Not all of that was done." after it. A reply that
  claims more deeds than the actions that succeeded is checked once the same way. More ways of saying
  something was done count as a claim ("Reminder set for five.", "Screenshot taken.", "The file has been
  written."), and a short factual answer no longer does ("Created by Valve.", "Opened in 2015."). A reply of
  several lines, such as instructions you asked to hear, counts only by its first and last lines.
- Asking to change the assistant's style no longer lets the model say the voice changed too: the style
  result says it does not change the voice. After a style or language change, callers heard in PC audio
  no longer get replies in the old style copied from what their call remembered.
- A closing "If you meant something else, tell me and I'll look again." is dropped like other closing
  offers.
- The first request after a style change, after Jarvis starts, or after a chat window opens or closes no longer
  reads the whole prompt again (5 to 8 s on this PC): the style and project notes now follow the date line, after
  what the model server keeps, the prompt read ahead at start holds the style note, and the hand-off to the chat
  is always offered, saying when no chat window is open.
- A question about a picture, sent with the request or from a screenshot Jarvis takes, is read at the
  highest thinking effort `thinking_max` allows, and the model is told that small text is easy to misread
  and to say when it is unsure. Screenshot reads of small game text were wrong with confidence until the
  model thought harder. Such a question now takes longer to answer.
- A tool call whose text holds a broken character (half of an escaped emoji) is now refused with a
  reason the model can fix, instead of failing later as an internal error when it is written or sent.
- Text on a web page or in a file can no longer make Jarvis forget your conversation without asking:
  forgetting now counts as an action, so with consent asked it waits for your yes.
- A model server that is slow to send the start of its answer, or sends a whole answer a byte at a
  time, no longer holds a request past `model.request_timeout_s`: the time limit now covers the whole
  call, not only the streamed words.
- A chat window opened with no saved conversation no longer takes in what another chat window was asked
  before it opened. A window reads the turns of the voice and never of another window; only the voice
  service takes back its own earlier turns after a restart.
- A plugin skill whose name two enabled marketplaces share is no longer read from either, so an always-on
  or hidden skill you chose cannot be replaced by another marketplace's skill of the same name.
  `jarvis doctor` names both marketplaces.
- A blocked audit log no longer holds a request up for good. Each event waits at most two seconds
  for the log's lock; after that it goes to the service log, as any event that cannot be written does.
- The cap on actions in a window is dated when Jarvis gets the shared count, not when it began
  waiting for it, so a wait on another Jarvis process no longer makes an action age out early.
- Asking to move the music to "the bedroom" when there is a "Bedroom 1" and a "Bedroom 2" (or to add a song to
  "road trip" when there are two such playlists) now asks which one, instead of taking whichever Spotify listed first.
  A name said in full still goes to that device or playlist at once, even when another name differs by one character.
- Queueing a song again after it has played no longer answers "sent to the queue a few minutes ago" for half an
  hour: when Spotify's own queue could be read and does not hold it, the song can be queued once its length has passed.
- A Spotify rate limit with a huge wait (a day, or a faulty number) no longer blocks every Spotify call
  until Jarvis restarts: the block lasts an hour at most, then one request goes out to check. A wait given as a
  date is read as that date instead of one second, and a long wait is told in minutes or hours.
- A Spotify that is set up but not logged in no longer retries and logs a warning every minute: Jarvis
  says so once, waits for the login file to appear, and starts when it does. A refresh that keeps failing is
  tried less and less often, up to the normal refresh period, instead of every minute for ever.
- After Spotify's library failed to load, a request no longer waits hours for the next try (or, with a short
  refresh period, re-sends all four requests on every play): it is asked again a minute later.
- A request to do something later, set while Jarvis had words from a page or a file in front of it, is now
  asked about once as it is set, even with consent bypassed; from PC audio it is refused. Before, such
  words could set a repeating request that then acted on its own. Reminders are not affected.
- A forecast with no chance of rain for a day or hour no longer says "0 percent chance of rain", and a
  week missing any day's chance no longer says "little rain expected".
- A screen watch no longer misses its alert when the model answers with a quoted, bold or italic YES.
- A tool hidden from the model for now (handing words to a chat window that is not open) can no longer
  be run by naming it; the model is told there is no such tool.
- The project folder a coding app opens a conversation in now reaches the model as the app's data, so
  an odd folder name cannot pass for Jarvis's own instructions.
- Jarvis no longer starts a voice recording when you ask it to sing or speak: `voice_record` is for when you
  ask to record, save or keep the audio. It still asks first (and runs unasked with `bypass_consent` on, as it
  records only what Jarvis itself says or sings, and writes nothing until it is stopped).
- Giving PC audio your tool access now waits for your confirm key, even with `bypass_consent` on: a spoken
  yes is not enough, since a caller's voice played through the speakers can reach the microphone and say
  one. Taking the access back is still never asked about. Where there is no confirm key (the chat window,
  `jarvis ask`), use `jarvis pc-audio --authority on`.
- A long request in the chat no longer looks stalled: its working line, at every verbosity, now starts with
  the step it is on and the last thing it did ("step 9 · Created game.js · Thinking · about 1.2k tokens").
  When you stop a request with Esc, the reply says what it had done so far (the newest five actions, or
  that it had only looked things up) instead of nothing; a spoken request that is stopped stays quiet.
- Calling off a waiting restart, shutdown, suspend or log-out is never asked about now, even with consent
  on: the extra question could outlast the ten seconds before the change. Every change is still asked.
- A restart or shutdown the system refused no longer leaves the power tool stuck saying a change is
  waiting; calling it off now also clears what such a change left behind.
- A question that opened while you were being asked about an action no longer gets extra time for the
  part of that wait before it opened.
- A coding session in T3 Code or another coding app no longer keeps asking the normal model after you ran
  `jarvis model normal` or coding mode went back to normal when unused: each request checks the model server
  is still in coding mode and switches it back, or answers with why it cannot.
- Pressing Esc in the chat while `/model` waits for a request to end now stops a switch that has not begun
  yet instead of switching the model anyway afterwards, and the chat says "Stopped." (the request is checked
  once, under the locks, so a switch already under way finishes).
- A call that starts while a request has let its mark go for its own mode switch (the prompt read ahead, a
  summary) now takes the mark itself and waits for the switch, instead of counting as holding it and having
  the model server restarted under it.
- A switch to coding or normal mode no longer says "loaded in N seconds" when the model was not loaded:
  it says "still loading" when the server was still loading it, and "model server restarted" when the
  model was left unloaded, and it keeps a load time only when the server reported the model loaded.
- A coding-mode switch that fails now puts the old model back in memory when it was loaded before, and keeps
  its note until the old server answers again, so a restart systemd accepted but the server skipped is
  made whole by the next switch instead of being forgotten. A model server that stops answering right after
  its load counts as not back, instead of "still loading".
- Waking the model at start no longer sends a load into memory a game took while it waited to retry.
- The screenshot tool's own notes no longer say that a request heard in PC audio can never take a
  screenshot: under the owner's grant it can, as the docs for that grant already said.
- Resuming music or video can name the player ("play VLC"). Before, Jarvis resumed whichever paused player
  the system listed first, and the owner could only refuse it.
- A screen watch for a freeze says that the window's picture has not changed for so long and that the
  program may be frozen, not that it is: an idle program that shows the same picture looks the same.
- A watch on a process no longer says it was stuck on a disk for thousands of seconds because the PC
  slept between two checks: time asleep does not count as waiting.
- Asking how the CPU is doing again later gives its load right now, not an average since you last asked
  (a game that had just pinned it read as nearly idle). A stalled disk or network share no longer makes
  Jarvis call an idle CPU overloaded.
- A reminder shown in a text front end no longer reads "Jarvis: Reminder: ..." with the label twice: the chat
  window, the line `jarvis acp` writes into a T3 Code reply, and the message pushed into a T3 Code thread
  (`[acp] push_to_t3`) all show "Jarvis: ..." and the words of the reminder. A reminder that is late still says
  how late. The pushed message's tag and format are unchanged.
- Skipping to the next or previous track now tells you which track plays. It waits a moment for Spotify to
  show it, says plainly when the same track is still on, and says when "previous" only restarted the track
  (Spotify does that a few seconds in) instead of saying "Done".
- "Volume up to 75 percent on Spotify" now changes Spotify's volume and not the PC's: the descriptions of the
  Spotify and PC volume tools and of their tool groups each say which volume they change.
- "Play some rock" no longer plays an artist named "Rock Music". A genre, mood or activity is its own kind
  (`genre`) of `spotify_play` and plays a playlist for it; an artist is for a named person or band.
- A request heard in PC audio under your grant can move, focus, float or close a window, or stop a
  program, only when one of its own requests opened it. Jarvis now knows those windows and programs by
  identity instead of by address or PID, both of which get reused, so a call can no longer close or stop
  something of yours that took over an old address or PID, or a program that was already running.
- Stopping a program is refused when one of its windows shares a workspace with another program's
  fullscreen window, as closing that window already was (a game there can crash). The fullscreen
  program itself can still be stopped.
- Closing a window no longer fails just because its title changed while you were asked (a browser tab,
  say), when Hyprland gives the window a stable id that proves it is the same window.
- A process watch no longer says a program exited when its process entry merely could not be read; that
  counts as a failed check. A program that exits in the middle of a check is reported as exited.
- Opening a program stops waiting for its window as soon as you talk over Jarvis or hush it, and asking
  to open a program that is already open on another workspace now offers to move that window.
- Stopping a program is refused when Hyprland does not answer, because a fullscreen game cannot then be
  ruled out; it used to go ahead as if none was open. A fullscreen window with an unreadable field is no
  longer skipped by that check.
- Asking from PC audio to open a program that is already open elsewhere no longer suggests moving it,
  as a request heard in PC audio cannot move your window.
- The lines Jarvis says when an action was not done or no answer was found no longer open with "Sorry", the
  notes on a reply cut short or a repeating reply are said without brackets, and the note memory keeps for a
  request you stopped is never read out as part of a later reply.
- A melody written as bare notes, without words, is sung on "la" instead of being refused note by note, so
  asking for a tune no longer ends in "the singing tool isn't working".
- Revoking PC audio's authority now stops callers acting even with `bypass_consent` on: an action heard in
  PC audio without your grant that would need a yes is refused instead of run, so a caller can no longer
  resume or replace your music after you revoke.
- Words you ask to hear a number of times are said that many times even when they make a whole sentence
  ("Perfect." three times), instead of being cut short as a repeat.
- After you ask for a style and a language at once, or end one of them, the model is told exactly what changed,
  so it no longer answers as if the style you just ended still held.
- Asking how the PC is doing no longer blocks a shell command or closing a window afterwards. The processor's
  name and disk labels `pc_stats` reads from the system are cut down to letters, digits and a few signs (at
  most 80 characters), so they cannot carry instructions, and the result stays Jarvis's own words unless it
  names programs.
- The question before a write to a folder outside your home names its folders without an empty one ("todo.md in
  sub in notes in data").
- The weather line reads well for every condition: "Today will be foggy with frost", "It's 3 degrees and
  thunderstorms with hail".
- Several media players are read out as "firefox is playing and vlc is paused", not with a semicolon.
- A refused file read or write (outside the folders, private, hidden) is told to the model as `Refused:`, not
  `Failed:`, as other boundaries are; a search whose engines did not answer reaches it as outside text, with the
  engines' words kept apart from Jarvis's own.
- The question for a `run_command` command too long to read out says so and shows the command as written, instead
  of seeming to have read it out.
- A screen watch's alert now shows in the chat window and T3 Code as well as being said, as a
  reminder does, written with the program's PID and the exact seconds the spoken line leaves out.
- Setting the PC's volume while its sound is muted says it is still muted, instead of only the new level.
- An announcement pushed into T3 Code whose `t3 thread send` answered too late is no longer sent again in the
  next reply; it may already have been delivered, so it is kept as sent.
- Reminders: a reminders file that cannot be read (left readable by others after a restore, say) is no
  longer read as empty and then written over by the next reminder; Jarvis says it could not be read and leaves
  it as it is. A damaged file is kept beside the new one as `schedule.json.damaged`. A job whose time passed
  while the voice service was down is listed as overdue, not as an upcoming time. A weekly job set to start
  "tomorrow" repeats on tomorrow's weekday, not today's. A job number in other digits ("²") is refused as not a
  number instead of failing. Setting the clock back no longer stops Jarvis from seeing new or due jobs for that
  long.
- A due job is marked started in the same write that takes it from the file, so one Jarvis is stopped before
  saying is still listed. A repeating job that comes due again while you dictate or a meeting runs is said
  once afterwards, not once per time it came due; how late a held job is counts up to when it runs, so one kept
  waiting behind another too long is missed rather than run late. A reminder due just as Jarvis stops is kept as
  stopped, not done.
- `/forget all` in the chat no longer races a T3 Code session being opened at the same moment: the session
  could come back with turns that were about to be deleted and write them back. It also deletes the copies
  Jarvis sets aside when it cannot read a conversation, and when it fails part way it says what it already
  deleted instead of "nothing was forgotten".
- In T3 Code, a message sent while a stopped request was still ending is no longer run on a session you
  closed and reopened in the meantime. At most three messages wait for a stopped request; the next is told
  Jarvis is busy. Closing the connection waits one shared limit for them, not ten seconds for each.
- A stop that comes after you said yes to an action but before it began now cancels it; the action no
  longer runs once the request was stopped. A look-up that was still waiting for its turn when you stopped
  does not start either. Work already running keeps its real outcome.
- With PC audio on, an idle Jarvis no longer starts `pw-dump` every two seconds: one long-lived `pw-dump
  --monitor` follows PipeWire's graph and Jarvis waits for it to change. An app stream that holds no sound
  (a paused tab, a call between voices) is no longer recorded, which started and stopped a recorder every few
  seconds. While Jarvis is paused, a model server that stopped is not started again until you resume. A call
  that starts while Jarvis waits for your yes counts as other speech, so its first words cannot be taken as
  your answer.
- The voice service is quieter and keeps fewer things open at the wrong time. `jarvis pause` now closes the
  PC-audio recorders and stops looking for app streams until you resume. The service's own notices (the model
  server keeps failing) wait while you dictate or a meeting runs, like reminders. A reply cut short by `jarvis
  hush` or a pause is remembered as only what you heard. Saying the wake word while Jarvis waits for the confirm
  key now takes what you say next as a new request. Speaking over Jarvis works again after the microphone
  briefly failed during a long request.
- The control socket (`jarvis status`, the bar, the chat window) now holds a connection for 2 seconds in all
  to send its request, not 2 seconds per byte received, and serves at most 32 connections at once, telling
  one more to try again. Before, a program sending a byte every 1.5 seconds kept a thread for about 25 minutes,
  and nothing limited how many.
- `jarvis doctor` on a machine that only serves the model (a Strata backend) now says when its Strata is behind,
  as it does elsewhere; before, the backend's report left the update check out although `jarvis update --apply`
  updates that Strata.
- Cleaning up old Strata versions no longer deletes a Control or engine folder that your Strata run config
  (normal or coding) still names a file in and the version in use lacks; it keeps the folder and says why.
  The engine before a new one that Strata could not fully test also stays across later updates, until the new
  engine has run, not only during the update that installed it.
- A `jarvis update --apply` that fails before it changes anything (a file you edited blocks the merge, say) now
  starts the voice service it stopped again. Before, the same edit that blocked the update also blocked the
  rollback, which left the voice service stopped.
- `jarvis update --apply` no longer says Strata was updated while the model server is down. After the install
  it starts the model server and the voice service one by one (a server that fails to start no longer keeps
  the voice service down), and reports the update only once the server answers; otherwise it says what is
  not running and keeps the old Strata versions.
- `jarvis update --apply` no longer test-starts a new Strata engine into too little memory. It checks the
  model against the free memory before it stops anything, and again once the services are down; when it does
  not fit (a game is running), the Strata update waits for the next apply, says so, and `jarvis doctor` names
  the wait. Before, the test start loaded the model outside Jarvis's memory check, which is how a terminal was
  killed beside a game.
- A plain "Victoria" in the time or weather tools is looked up as a city, not answered as the Australian state
  (the state is offered beside it, as for Georgia); "Victoria, Australia" still means the state.
- The preview server drops a connection that does not finish its request in 10 seconds and serves at most 48 at
  once, so a program on this PC that opens many half-finished connections cannot hold a thread for each.
- A web page that sends its answer a byte at a time is dropped when the 15 seconds for the whole read are up,
  headers included, instead of holding the request (and one of the eight connections) for as long as it likes.
- A web page that names a charset that is not text (`hex`, `zlib`, `idna`) is read as UTF-8 instead of failing,
  and an address httpx cannot request (a control character, a bad internationalised name) is refused as a page
  that cannot be read instead of failing as an internal error. The IPv4-translated form of a private address
  (`::ffff:0:a00:1`) is refused like its IPv4 address. A compressed answer from the weather or Reddit service is
  cut at its 1 MB cap while it is inflated, not after.
- The calculator reads a decimal from the digits you gave it: `123456789012345678.5 - 123456789012345678` is
  0.5 and `1.00000000000000000001 - 1` is 1e-20, not 2 and 0. `sin(pi)` and `cos(radians(90))` are 0, not
  1.2e-16; `tan` at 90 degrees is undefined instead of a huge number. `17 mod sqrt(4)` and `17 % pi` are remainders,
  `.5%` is a percentage, and `7%-3` is refused as unclear (write `7 % -3` or `7% - 3`).
- Singing refuses a word that is not in Latin letters, with the reason (singing is in English), so the model
  writes it as it sounds instead of the singer reading out the names of its characters. Fullwidth letters are
  treated as plain ones; accented Latin letters are still sung.
- A file Jarvis writes in parts now comes out as written: `append` no longer adds a line break to the
  end of each part, so a part cut in the middle of a line joins the next one, and `replace` with nothing
  leaves an empty file instead of one line break. Editing or replacing a file under your home that has a
  second name on disk (a hard link) is refused, as reading and adding to it already were.
- A search with a regular expression that has a conditional group, such as `(x)?(?(1)a|b)`, no longer fails
  with an internal error, and the helper process it starts is stopped even if it cannot be reached.
- Showing one of Jarvis's own configuration files hides more secrets: names run together (`secretkey`,
  `accesstoken`), a singular or plural name (`credential`, `keys`, `passphrase`, `auth`), several assignments
  on one `Environment=` line, values in an inline table or in JSON on one line, the value after
  `--api-key`, and values that run over several lines. Private files now create every folder above them as
  private, not only the last, and one that is not text is reported as a file error, not a crash.
- Commands from `run_command` and `pc_shell` are now read the way bash reads them, so Jarvis asks
  first even with consent bypassed. Before, a `#` inside a word hid the rest of the command, as did
  a second `find -exec`, a command name held in a variable, a command passed to a wrapper as one
  string (`watch 'sudo reboot'`), a shell reading from a pipe, and `python -c`. Any command Jarvis
  cannot read for certain now needs your yes. Missing system, git and publishing commands were
  added. In coding mode, a command asked for after Jarvis read a page, file or issue is asked
  about, not run. Inside the sandbox, git's settings and hooks are read-only, so a command cannot
  plant something that runs at your next `git status`. A scheduled job can no longer run a
  `pc_shell` command.
- Screen watches (`pc_watch`, `pc_watches`, `pc_watch_stop`) are offered by the running voice service. They
  were built only for an untagged agent, so `jarvis run` never offered them. While a watch waits at the lock
  screen, Jarvis asks whether the screen is locked less often the longer it stays locked, up to once a
  minute, instead of every five seconds all night.
- A Strata run config that loads the speed projection the way Strata's setup writes it
  (`--control-vector-scaled FILE:1.0`) is no longer refused as naming a missing file: the scale after the
  colon was read as part of the file name. After a Strata update such a vector moves to the version in use and
  keeps its scale, as a plain path already did.
- Loading the model no longer gets your terminal or another app killed. The server now runs in
  `background.slice`: loading the model page-locks tens of GiB, and in `app.slice` that counted as the apps'
  memory pressure, so systemd-oomd killed the app reclaiming hardest (a terminal, twice). `jarvis restart` or
  `jarvis setup` rewrites the unit.
- Jarvis's instructions are true to its tools again: the research guide no longer has a fixed year to
  search with (it takes today's from the clock), the files guide teaches the `edit` mode and file search,
  and the chat's answer is no longer called spoken.
- `read_jarvis_file` reads Jarvis's config file and `voxtype.toml` again, with their secrets
  masked. It had refused both as private since the file tools were kept out of Jarvis's config folder.
- A reply that names your Liked Songs (an echo of Jarvis's own instructions, say) is no longer
  taken for a claim that something was liked. When Jarvis is challenged on a reply, it now gives
  its answer again in full, since you never saw the challenged one.
- An ACP client such as T3 Code is no longer told to show pictures with tools it is not offered.
- A short follow-up is read in light of the conversation: a name said right after a style change
  is taken as a style to try rather than played on Spotify.
- A call heard in PC audio keeps its own conversation, so a caller's follow-up ("from now on in Chinese",
  "and the second one?") has what was said before it; every request from the call used to start with no
  history. It is kept in RAM, never mixed with yours, and forgotten after 5 minutes of quiet (ADR 0003).
- A turn the other channel finished while a request here was running is remembered before that
  request's turn, in the order the two happened, instead of after it.
- A reply that says Jarvis changed something (patched, fixed, edited, updated, verified, tested,
  installed) when no tool did is challenged like other false claims, also when the claim follows
  "and", "so" or "then" ("I found the bug, so I patched it").
- A tool call the model writes into its text instead of making it is never spoken or shown: the
  words before it are the reply, and with none the model is asked once to make the call or answer.
- A call refused before it ran (a window close heard from PC audio, say) may be made once more
  after something changed, then counts as a repeat, so the same refusal no longer fills the turn.
- A reply call without words is no longer refused as a repeat when the model makes it again: the
  model is asked once for words, then the owner hears "Done." or that there is no answer, instead
  of nothing until the step cap.
- A request answered anew after a mode switch can still read a search result found before it, and
  its remembered turn keeps what was looked up before the switch.
- A summary the length cap cut off keeps only its whole sentences, and one with none is not kept.
  When the summary still leaves the conversation over its room, the oldest turns are dropped as
  well, so the next request does not summarize the summary again.
- A second `jarvis chat` window no longer opens over the first; both saved the one conversation
  file and the last write won.
- Voice and chat read each other's turns as far back as the voice conversation is kept
  (`agent.memory_idle_s`), not a fixed 15 minutes.
- A plain file in a plugin's `skills` folder, such as a README, is passed over instead of being
  reported as a skill folder with a bad name.
- The model server no longer stays down after it was killed outright: its unit deletes the ready file
  a killed server leaves before each start. Before, `strata serve` refused to start beside that file,
  every restart failed, and the start limit left Jarvis without a model until the file was removed by
  hand.
- A switch of modes that only restarted the model server, with no model to load, no longer records
  that restart as the load time, so the next switch no longer promises "about 5 seconds" for a load
  of nearly a minute.
- Jarvis can check the pages it builds: `browser_screenshot` now gives the model the picture it shows
  you (as outside data), `browser_open` opens the preview's own address in the preview instead of
  asking for a web search first, and `browser_preview` passes a `?query` or `#hash` after the path to
  the page instead of looking for a file with that name.

- The voice service avoids loading the coding model at startup when its idle timer has already expired.

- Memory: a request the model never answered is no longer remembered or shared as a turn; a
  request too long for the model's window (Strata's 400) now makes room by forgetting the oldest
  talk and says to ask again; the server's own token count corrects the 3-characters-a-token
  estimate; one turn too big alone is cut to fit instead of wiping the conversation; an unreadable
  saved conversation is set aside instead of overwritten; "forget" clears what every mode's tools
  kept; a restarted voice service takes back its own recent shared turns.
- The picture reader now comes from the newest Strata engine by version, so engine 0.1.100 counts as
  newer than 0.1.69.
- The first write to an older shared conversation file preserves each channel's read position, so
  a chat window keeps only one copy of a voice turn it has already read.
- A wake word from PC audio leaves your reply playing, including when Jarvis also detects its echo
  in the microphone. Your voice can still interrupt, and a named app can interrupt a PC-audio reply.
- A reply that falls into repeating one sentence is cut before its third time, aloud and in writing, with a
  short note (#70); twice on purpose ("Knock knock. Knock knock.") stays.
- A file whose name is not valid UTF-8 no longer breaks the conversation: listing its folder made every
  request after it fail, since the name could not be sent to the model. Such a character now shows as �.
- Spoken replies say a sum of money the way people do ("50 dollars", not "dollar fifty"), a path or a file
  name as its name ("saved it to mix"), and leave out hashes and IDs, which were spelled out sign by sign.
- A spoken greeting gets a few words of Jarvis's own again. The voice prompt's one sample greeting
  ("Hey. What are we listening to?") came back word for word every time.
- An action that read other programs' words first (closing a window lists the windows, whose titles count as
  outside text) can end in silence again: `stay_quiet` was refused there, so Jarvis spoke after it.
- `pc_volume`'s description names `spotify_change_volume` for turning Spotify up or down: with Spotify playing,
  "louder please" turned up the whole PC.
- With `tools = "routed"` the model can read a listed skill on any request: `read_skill` is a core tool, where it
  was in the `guides` group, which a request loaded only by chance. The router benchmark read none of 9 expected skills.
- Jarvis's prompt distinguishes closing one window from stopping the whole program.
- Web search found nothing for hours at a time: SearXNG's default engines answered with a CAPTCHA,
  "too many requests" or "access denied". Jarvis's SearXNG now also asks Bing, Yahoo and Yandex, which kept
  answering. When every engine refuses anyway, a search says which ones refused and why, instead of
  "found nothing", so Jarvis can tell you search is blocked for now rather than that the web has no answer.
- `jarvis doctor` warns when a mode would be decoded greedily: Strata keeps a request with no sampling
  greedy on a run config that drafts with MTP, and coding mode's default `temperature = "model"` sends
  none. Coding runs of 8,000 tokens were decoded that way, the decoding Qwen's card warns repeats itself.
  The docs no longer say `"model"` always gets the model card's sampling.
- `write_file` limits each part to about half the reply budget, up to 20,000 characters.
  The coding prompt and the error for an oversized part give the same limit. Long reads
  and writes use successive tool calls.
- Coding mode: one model call may take 600 s (`coding.request_timeout_s`; it was `model.request_timeout_s`,
  120 s), so writing a file or thinking harder with the coding model no longer ends in "My model isn't
  answering right now". It thinks with 2048 tokens (`[coding.chat] thinking_tokens`, was 1024, which the
  model used up in a third of its calls), and samples as the model's card says (`coding.temperature =
  "model"`) instead of at 0.2.
- With `tools = "routed"` a follow-up request keeps the tool groups the conversation loaded, so "keep going"
  no longer calls a file tool that was not offered and spends a call loading it again (ADR 0022, amended).
- File text keeps its leading spaces and line breaks: `write_file`'s `content` was trimmed like a name, so
  a file lost the spaces its first line began with.
- The model server runs in the folder Strata's run config names (its control release), not in Strata's
  older terminal folder.
- T3 Code's model menu titles each of Jarvis's modes with its model's short name (the run config's name
  without the quantisation tag, at most 26 characters, led by the mode when both come out the same), because
  the full name with the mode was cut off. A mode whose run config cannot be used is titled "Coding model not
  ready" (or "Normal model not ready") instead of the error, which `jarvis model` still gives in full. T3 Code
  does not show the description, which says what the mode is for; the chat's `/model` menu does.
- `jarvis update` starts the learned expert profile of both modes' models before its health check, so an
  install with a coding model of its own is no longer rolled back for it. `jarvis setup` refuses a coding
  model whose expert profile cannot be started before it saves anything, and says so when only the other
  mode's cannot.
- Typing `/model ` in the chat no longer ends it when the config cannot be read.
- `jarvis setup` starts the learned expert profile of both modes' models, so `jarvis doctor` no longer fails
  for the coding model until the first switch to it.
- The model no longer switches modes, either way, to answer a question about them. A needless switch
  restarts the model server.
- A T3 Code thread goes on after Jarvis or T3 Code restarts. `jarvis acp` keeps each session's
  conversation and answers `session/load`, so the app reopens the thread instead of failing with
  "Provider session failed to open"; the remembered turns are sent back and the conversation goes on.
- `/clear` in a T3 Code thread starts the conversation afresh. T3 Code sends it to Jarvis as text, and the
  model answered that it could not clear; `jarvis acp` now offers the command and runs it itself.
  It works while a confirmation question waits too; the question is declined. The kept sessions
  follow the chat's privacy settings: `chat.archive_keep = 0` keeps none, and `/forget all` deletes them.
- `/forget all` in the chat with `chat.archive_keep = 0` no longer stops at "The archive is off": it deletes the
  T3 Code sessions kept before (they stayed until the next `jarvis acp` started), forgets the conversation in the
  window and says what it deleted.
- A crash while Jarvis wrote a kept T3 Code session left a hidden temp file in `acp-sessions/` for good. Deleting
  the kept sessions (`/forget all`, `chat.archive_keep = 0`) now removes such files, and pruning old sessions
  removes those over an hour old.
- After `/forget all` in the chat, a `jarvis acp` that was already running no longer writes its open T3 Code
  threads back: each forgets what it remembered before its next reply and keeps only what is said after. A reply
  that was being written while the files were deleted leaves none behind, and a failed deletion forgets nothing.
- A prompt typed right after `/clear` in a T3 Code thread, while `/clear` waited for a stopped request to end,
  could begin first and make `/clear` answer "a request is still being answered". `/clear` now goes first and the
  prompt runs on the cleared conversation.
- `/clear` in a T3 Code thread while a confirmation question waits declines it with its own audit reason,
  `cleared`; the log read `closed`, as if the session had been closed. The action still does not run.
- A question that waits in a T3 Code thread and is declined because the request was stopped (`session/cancel`) is
  audited with the reason `stopped`; `closed` is kept for a session or connection that really closed. The action
  still does not run.
- The model server no longer starts a load that does not fit in memory. With a game running and 13 to
  20 GB of RAM available, starting Strata read about 39 GB of experts into RAM, the kernel failed page
  allocations and the game's process died. `jarvis start`, `jarvis restart`, a switch of modes, a model
  load and the server's own unit now compare the model file's size with `MemAvailable` and refuse, with
  the figures and nothing started, when the load would leave less than `strata.min_free_ram_mib` (4096).
  `strata.allow_low_ram` loads anyway; `jarvis doctor` reports the check; `jarvis update` skips only the
  server's restart when it would not fit. Each refusal is audited as `ram_refused`. `jarvis start` and
  `jarvis restart` now report a server that did not start, and a check that crashes lets the server
  start. `jarvis setup` or `jarvis restart` writes the unit's check
  ([docs/configuration.md](docs/configuration.md#refusing-a-load-that-does-not-fit),
  [ADR 0029](docs/adr/0029-refuse-a-load-that-does-not-fit.md)).
- A reply no longer starts with "[looked up: …]": the notes memory puts before a remembered reply are
  stripped when the model copies them, as "[actions taken: …]" already was. So is the `<data origin="…">`
  wrapper memory puts round a reply that drew on outside text, with the notes inside it: a reply that
  copied it showed the tag in the chat and the note in T3 Code, and a voice would have read both out.
  The wrapper's closing tag goes wherever it falls in the reply, not only at its end. A reply that begins with
  "[" or "<" waits only while it could still be a copied note or wrapper, and is spoken as it is written
  otherwise, with a copied note or wrapper left out. A note that holds brackets is stripped whole, and the
  wrapper tags are matched in any case.
- Spoken replies: a dash is a pause instead of a run-on (between numbers it is "to"), a unit sign after a
  number is said as its word ("22 °C" as "22 degrees Celsius", "12 km/h" as "12 kilometres per hour",
  "48 GB" as "48 gigabytes") instead of spelled out, a web address is said as its site, and a table's
  rules, code fences, "→" and "~5" are no longer read as signs. "a.m." and "p.m." no longer end a
  sentence, so "11 a.m. on Sunday" is spoken in one breath. A range says "to" after a unit sign too ("5 km – 10 km")
  and when written with hyphens before a unit or a percent ("5-10 km", "10-20%"; dates, versions and other
  dotted or dashed numbers of more than two parts are read as written). An en dash between plain lowercase
  words is a pause, and one in a sum ("3 – 2 = 1") is "minus" but after a word ("Quick math – 2 + 2 = 4")
  is a pause; a spaced hyphen between letters standing for numbers ("x - y") keeps its minus, but not
  after a name ("Vitamin C - a great source"); "about ~5" is "about 5"; "GB/s", "MB/s", "KB/s",
  "Gbit/s" and "Mbit/s" are said as words. "a.m." and "p.m." at the end of a line end the sentence
  ("Dinner at 7 p.m." then a new line), mid-line they still do not.
- `pc_stats` names a disk the same way in its figures as in its verdict: "Home disk" and "Root disk" instead
  of "Disk ~" and "Disk /", so a window shows the same words the voice says.
- With `format.thousands_separator` set to a space or an apostrophe, the voice was told to write "25 000",
  which is read aloud as "twenty-five zero zero zero". The voice now writes such numbers without a mark,
  in its replies and in the calculator's answers; the chat keeps the mark you chose.
- `pc_stats` lists a file system once (by its mount source) when the home folder and the root are two btrfs
  subvolumes of it.
- Coding mode no longer lowers the chat's memory: `[coding.chat] memory_tokens` is unset by default, so it
  keeps `chat.memory_tokens` unless set. `[coding]` can now set `kv_resident`, `keep_in_ram`, `pictures` and
  `effort_position` for coding mode, like `[strata]` (#57).
- With a shared Strata run config, the ACP coding provider keeps the current model mode and
  uses the normal context budget. Coding requests hold off automatic model restarts while they answer.
- ACP cancel and close stop deferred prompts and suppress late chunks. Confirmation answers are
  accepted only after the question is written. Announcements rejected as busy stay queued even if
  T3 Code delivers them before the push command returns.
- T3 Code announcement key creation refuses a lock file with the wrong type, owner or permissions.
- A PID or window number counts as read only when its whole row reached the model: a listing the
  agent cut to fit its cap no longer lets a later call take a row the model never saw. A call that
  was refused before it could run (a listing not read yet) may be made again in a later step, and a
  watch that would fail for want of a target, a condition or pictures is refused before the question.

- `stop_process` and a process watch take only a PID from a `find_processes` listing the model has
  read, as a window number must be: one written beside its listing, in the same message, is refused.
  A process watch that would be refused (outside text, a PID not listed) is refused before the
  owner is asked about it.

- Web reads and the browser no longer reach a public address on one of this PC's own networks: its own
  addresses, and a network it reaches without a router, such as the home network's global IPv6 prefix
  (checked at each connection, including for embedded IPv4 addresses). Missing route or local-address
  data now blocks the connection. Site-local IPv6 (`fec0::/10`) is refused too.
- Browser confirmations reject ambiguous links, name the full host and require interactive input under
  `jarvis ask --yes`. A lost browser reply after sending an action is reported as uncertain. Pages keep
  their visible text when Chrome has already omitted hidden text; a page too big to check for hidden text
  shows nothing, and the model is told why.
- The browser proxy caps unauthenticated connections and request headers. Preview startup verifies its
  open folder before serving and closes it if startup fails. Directory URLs redirect to the correct
  index URL.
- The chat archive survives a write that was cut short: moving a conversation kept in the first format is
  made again from that file, a half-written log line no longer swallows the next entry, and files no
  listed conversation owns are deleted once they are an hour old. `/forget all` that cannot delete says so
  and forgets nothing. `/compact` is written to the archive, and `/clear`, `/resume` and `/forget all` read
  the log's last events first, so none lands in the next conversation. A chat closed before its request
  began is still archived.
- A request the model answered while the conversation held outside text now keeps that mark itself: what the
  model wrote then may repeat that text, so actions still need a yes once the turn it came from is forgotten. A
  request stopped while the model was writing keeps the mark too once any of its words were said or shown.
- A voice-service restart that fails after `/config` is now shown in the chat, saying the old settings still
  hold; it went to a hidden error stream before. A setting is audited only once it is saved, and acting without
  asking turned on from the chat is recorded as `consent_changed`, as `jarvis consent` records it.
- A tool call's arguments now count toward the context: a long file being written was counted as almost nothing,
  so the check that clears a long request's oldest results to fit the window, and the remembered conversation's
  size, came out too low.
- A request you stop (Esc in the chat, or speaking over Jarvis) is no longer forgotten. It is remembered with
  what it looked up and a note that it was stopped, so the next request does not search all over again or lose
  the task, and the audit log's `reply` says `stopped`. A stop now takes effect while the model is still
  thinking, not only once it starts to answer. In the chat, a request that ends without words says so instead
  of showing nothing. A reply the model wrote whole is not marked stopped when you speak over its last words.
- A long file is no longer lost to the reply cap. A call the cap cuts off is not run: the model is told how much
  one answer holds and writes the text in parts, adding each to the file, and the cut text no longer fills the
  context. A second cut call ends the request with a reply that says so, instead of retrying until the steps
  run out.
- A wake word heard in PC audio with no request after it is no longer dropped silently: the log now says why
  (no speech, too little speech, the loop busy, paused or still holding another one).
- PC audio keeps listening through the no-speech window when the wake phrase is still
  audible at detection, so a pause before the request no longer cuts off capture early.
- If the same wake phrase reaches PC audio and the microphone, Jarvis keeps the direct
  capture when it started first. A later wake no longer changes the source of a mic request
  already matched to PC audio.
- With barge-in enabled, a wake phrase from a named PC app can start a request while Jarvis
  is speaking. Jarvis stops the reply once it captures the new request.
- A request to say a phrase a specific number of times uses the speaking voice. Jarvis
  expands the count within the spoken reply limit, so the model writes the phrase once.
- With PC audio on, Jarvis no longer tells you it cannot hear it: the voice prompt says whose audio it hears and
  that a request from there is that person's, not yours. With it off, the prompt says Jarvis cannot hear it.
- A follow-up on something Jarvis looked up no longer sends it searching all over again. Each remembered
  request names what it looked up (the searches and pages, as data when they came from outside), and a page read
  in the conversation is kept for 30 minutes, so reading it again needs no network. An address the owner
  wrote can be read again in a later request of the conversation, the 30 minutes count time asleep, and of a
  request's look-ups the newest are kept, with their words only and no address cut short.
- `jarvis doctor` checks for `pw-dump` whenever Jarvis needs to know what else plays, which by default it does
  (follow-ups stay shut while other audio plays), not only for PC audio.
- Where the system cannot tell whether the speech model is in memory, a wake word no longer reads all of it
  again within 5 minutes of the last whole read.
- `jarvis doctor` notes a lock limit on the model's memory only when the model is larger than it.
- After writing a file, the model is told its full path and link, so a link it gives the owner points to the
  right home folder instead of a guessed one.
- `pc_media` binds a command to the players it is for before any question, and the question names them
  ("pause firefox and spotify"); a skip not answered in time is reported as uncertain, so it is not sent twice;
  a player that closes while it is listed is left out, and a player's own error words are not passed on.
- Turning the PC's volume up when another program set it above 100 percent no longer lowers it.
- A Spotify seek past the end of the track asks to jump to its end, at the time it really goes to; a playlist
  whose id is not a Spotify id is not offered.
- Look-ups approved in one message no longer run when Jarvis is stopped while a later one of them is asked about.
- A request that used up its tool calls or its time now still says the answer the model gave on its last step,
  instead of "That needed too many steps".
- Clearer words: `pc_media` says "Nothing is playing." when no player plays, the Spotify device list marks
  the active device "(playing now)", and a reminder given two times says to give only one.
- Speech remembers a reply that drew on outside text (a search, a page, a song name) as data, as the chat does,
  so "what was the second one?" has the answer to go on. While it is remembered, an action the model chooses
  asks first; a plain command does not. It was left out of later requests before.
- A scheduled request keeps where its request came from. One first heard in PC audio runs as PC audio when it is due,
  and one added while outside text (a web page, a file, a remembered answer) was in the conversation runs with that
  text counted, so its actions need a yes as they would have then. Requests the owner alone asked for still run
  unasked ([ADR 0011](docs/adr/0011-reminders-and-scheduled-requests.md)).
- `tools/idle_check.py` no longer reports "ok: idle" for the GPU when it could not see the process's GPU use
  (Strata's ROCm engine publishes no per-process engine time): the verdict says it was not measured, and
  each card's whole busy share over the window is shown beside it, also when another process of the tree
  publishes counters.
- A place said with its state or country, "Springfield (Illinois)" or "Lisbon, Portugal", is found for the time
  and the weather: the geocoder takes only a name and found nothing for the whole phrase, so the name is
  looked up alone and the qualifier picks among the matches; with several ("Springfield, Illinois, USA") the
  place most of them name wins.
- Spotify's "Restriction violated" (shuffle, previous or a seek that what plays now does not allow) is said as
  what it means, that Spotify does not allow that command here and nothing changed, instead of a raw 403.

- `audio.transcribe_threads` reaches the GGUF engine too; before, only Whisper got it and the GGUF engine used
  its own default.

- A step that may only answer (after a repeated call, or a request's last step) no longer makes Strata read
  the whole prompt again. It kept the tool list out of the request, which changed the prompt Strata had
  pinned; now the tools stay and the model is made to answer through `no_action`. A call to any other tool
  on that step is still not run ([docs/models.md](docs/models.md#warm-up)).

- The audit log could grow past `max_bytes` when several writers ran at once on a busy PC: a writer that
  had just rotated a full log reopened the new one and wrote without checking its size, though others may
  have filled it meanwhile. The size is now checked again after each rotation. No event was ever lost.
- `jarvis restart` writes Strata's profile and unit from the config, so a `strata` setting changed there
  reaches the model server. Before, only `jarvis setup` wrote them: a `strata.context` of 49,152 in the config
  left Strata running at 24,576 while Jarvis planned for the larger window. The voice service's unit is left
  as `jarvis setup` wrote it, so a restart run from another checkout does not move the service there.
- The time or weather in a US state, a Canadian province or territory, or an Australian state or territory is
  its main city's ("Texas" is Houston's), and its time is worked out on the PC. Before, the place went to the geocoder
  as said: its best "Texas" is a village in Mexico, "California" a town in Colombia and "Ontario" a city in
  California, and asking the model to name a city instead did not change what it passed. A bare "Georgia" is
  the country, and a bare "Washington" or "Quebec" the city; "Georgia state", "Washington state" and "the
  province of Quebec" are the regions. Since the model passes "the state of Georgia" as "Georgia", the time
  for a plain shared name also gives the region's when its clock differs, and the model answers the one asked
  for. A home set in `[weather]` is always the place it names.
- The calculator works out a factorial of a function's answer (`sqrt(9)!`, `abs(-3)!`) instead of
  reporting a function that does not exist, and refuses `5!!` with a reason rather than guessing between a
  double factorial (15) and two factorials (120!); `(5!)!` still works.

- A reminders file written by a newer version of Jarvis is no longer written over (losing its jobs) when an
  older one adds a reminder: the older one refuses and says why.

- A reminder repeating every few minutes or hours that starts on another day says which day ("every 30
  minutes, next tomorrow at 9:00 AM"), not only the time.

- A reminder or scheduled request the model asked for with a time that does not work (one that has passed
  today, two times, a day that is not one) is no longer "an internal error": the model is told what was
  wrong and can fix it, and so can a cancel by something other than a number. A `day` beside a repeat that
  sets its own days (`daily`, `weekdays`, `weekends`) is ignored. Found by a benchmark with a local model.

- A web page whose server names no charset is now read in the one the page declares (`<meta charset>`)
  rather than always as UTF-8, and a gzip body made of several parts is read whole instead of only up
  to the end of the first.
- The chat window's view of the voice service no longer misses a line written to the audit log just before
  it rotated.
- A Strata key written in quotes in its environment file (`STRATA_API_KEY="..."`) is now read without
  them, as systemd reads it for Strata. Jarvis used to send the quotes too, and Strata refused it.
- After a file was read, "what time is it" and the weather at home no longer ask first. Only a call that
  names a place sends the model's words off the PC; the time and weather here send none. This is what
  the configuration guide already said.
- In the chat window, a request sent while another is still working now stays in the box with its pictures
  and pastes, ready to send again. It used to be cleared, and the attached pictures were lost.
- A streamed model answer that stalls now ends at the call's time limit. The limit was checked only when a
  piece arrived, and the read timeout restarted with each one, so a stalled stream could run to about
  twice its time.
- PC audio from an app that plays through several streams is now heard whole. Only its first stream was
  recorded, which also weakened the check for other people's speech during a confirmation.
- `jarvis ask` takes a typed `y` as yes. It asked `[yes/no]` but read the answer as speech, where `y` is
  no, so a `y` declined the action.
- When the model answers a question with no words after looking something up, Jarvis now asks it once
  more for an answer, then says it found none. It used to say "Done.", which the claim check then turned
  into "I didn't manage to do that". "Done." is kept for an action that succeeded.
- Summarising the remembered conversation no longer happens silently at the start of a request, on that
  request's clock. It now runs right after the reply that made the conversation too long, while the reply
  is spoken and the model is loaded. With a cold model, the summary used to time out and the older turns
  were dropped instead.
- Time the PC spends asleep now counts. The PC-audio permission (`audio.pc_audio_grant_s`) and the
  conversation's idle expiry (`memory_idle_s`) ran on a clock that stops during a suspend, so a yes
  given to PC audio before a night asleep still held in the morning. They now run on the boot clock.
- A Spotify library refresh in which every request failed (Spotify erroring, the network down with the
  token still valid) is now tried again after a minute. It used to count as done, so the artist names that
  help speech to text stayed empty for `spotify.library_refresh_s` (six hours by default).
- A reply with a sentence that sounds like the wake word can be spoken over again once that sentence
  has played (a second later, for the wake model's lag). The guard used to hold until the whole reply
  ended, and it started when the sentence was made, which could be before the ones ahead of it had played.
- `write_file` no longer replaces a file you made read-only: a replace renamed a new file over it, which
  needs only the folder's permission. A read-only file is now refused for a replace and an append alike,
  before the question.
- An audit event is no longer lost when the log rotates while another Jarvis process (the voice service,
  the chat window, `jarvis ask`) writes to it, and a full log is rotated once rather than twice. Every
  writer now holds a lock on the log for the size check, the rotation and the write.
- Emptying or damaging the shared action count (`actions.json`) no longer lifts `boundaries.max_actions`:
  each process's own count must allow an action too. The shared file's answer used to replace it.

- "Play my liked songs" draws from the whole library: 50 songs picked at random from the newest page and
  three more pages at random places in it. It always played the newest 50 shuffled and said "your liked
  songs"; with more than 50 it now says "50 of your liked songs".

- Saving a setting (`jarvis setup`, `consent`, `pc-audio`, `wake`, the chat's `/config`) changes only that
  setting in `config.toml` and keeps the rest of the file, comments included. It wrote every setting with
  its value at the time, about 140 lines, so a default changed in a later version never reached the install
  and comments were lost. A setting set back to its default is taken out of the file. Defaults written by
  an earlier save stay until they are changed or removed by hand. Jarvis now depends on tomlkit (MIT).

- A question in the chat no longer takes words typed ahead as a yes. It opened with "Yes" chosen and took
  Enter, `1` or `y` for yes after 0.4 s, so the owner typing the next request could answer it. "No" is now
  chosen at first (Enter says no), `y` no longer means yes, and a `1` typed among other letters waits until
  the typing stops; `1`, or moving up to "Yes" and Enter, says yes.

- The calculator's `log` with one number is to base 10, as on a calculator: `log(100)` is 2. It was the
  natural logarithm (4.6), which `ln` still gives.

- The calculator bounds a logarithm like every other step: a 47-character `log` of a huge exact base ran for
  more than 30 s while it checked for a whole answer, and now answers at once. A logarithm to a base just
  above 1 (`log(5, 1 + 1/10**30)`) is worked out instead of failing with an internal error, and one too
  close to 1 to work out says so. A number with a leading zero is refused, so `min(1,000, 2,500)` says to
  write 1000 instead of answering 0.

- The calculator keeps a floor division exact: `(7 // 2)!` is 6 and `10**18 // 7` is 142857142857142857. A
  floor division of two exact numbers gave a plain integer, which a factorial or `round`'s digits refused
  and which was shown through a float (142857142857142864).

- A request that finds the model unloaded gives its first model call the 180 s the load may take on top of
  `model.request_timeout_s`. The request was allowed 270 s, but the call was cut at 120 s, leaving about 13 s
  for the answer after a load measured at 107 s while gaming; a slower load ended in "My model isn't
  answering right now."

- No follow-up window opens while another program plays audio (music, a video, a game, a call): anything the
  microphone heard for 6 s after a reply was taken as your next request, so sung or played lyrics started
  requests, and each reply opened the window again. Speech heard in the window is dropped too if such audio
  started meanwhile. `audio.follow_up_over_audio = true` keeps the window open over other audio.

- The chat no longer closes on a picture whose header claims more than about 179 million pixels (a big scan
  or map, or a crafted file): Pillow refused it with an error the picture check did not catch, and the
  window ended. It is now refused as too large to read, from the chat and from `show_image`, and any other
  failure while loading a picture leaves a note instead of ending the window.

- `files.deny` closes a folder however its path is written: `~/Documents/private`, an absolute path, a
  trailing slash or a leading `./`. Only `Documents/private` matched before; the other forms were accepted
  and matched nothing, so the folder stayed readable. An absolute path now also closes a folder under a
  read root outside home, and an entry that could never match is refused when the config loads.

- The calculator reads a percentage followed by a plus or minus as a percentage: `80 * 15% + 80` is 92 and
  `100 - 20% - 5` is 94.8. It read the `%` as a remainder and answered 0 and 100. A `%` with space on both
  sides (`17 % 5`) or between two numbers (`17%5`) is still the remainder, and so is `mod`.

- The wait for your answer no longer counts against a request's time limit. Reading a question out, waiting
  for a spoken yes or for the confirm key came out of `agent.max_seconds`, so an approved action could run
  and the reply still said "That took too long, so I stopped." or, with a few seconds left, "My model isn't
  answering right now." Once an action has run, the model gets at least 15 s to say how it went, and a
  request that runs out of time after acting says what it did instead of that it stopped.

- "Skip two songs" skips two: `spotify_next` and `spotify_previous` take a `count` (1 to 10), since a second
  identical call in one request is refused as a repeat. It skipped one and said two. A skip that fails
  part-way says how many tracks it moved by. To make room for the count in the default context,
  `chat.memory_tokens` defaults to 9,900 (was 10,000); a config that still sets 10,000 gets what the
  window leaves.

- An action that ran but did not end cleanly is no longer reported as not done: a shell command that
  exits non-zero, a program asked to stop that is still running, and a program that started without its
  window showing where asked. A reply may say what happened, instead of being replaced by "Sorry, I didn't
  manage to do that", and the chat's steps show "done, not cleanly" rather than "not done".

- A reply that says something was done is checked against what ran: only an action that succeeded
  counts, so after Jarvis has only looked something up (what is playing, a process list, a folder, a
  search) "Paused it for you" is challenged like any claim with nothing behind it. The check also knows
  the PC verbs (opened, launched, wrote, created, appended, ran, closed, killed, deleted, sent and the
  like), and a player command with nothing playing counts as not done.

- From the review of the run-config change: a model whose drive is not mounted when Jarvis starts is known
  again by its path, so a request says the model file is missing at once instead of waiting for the server,
  and pictures stay on for when the drive is back. `jarvis setup` refuses a run config whose engine would
  fill the card with its expert cache unless `strata.vram_reserve_mib` is set, and `jarvis doctor` fails
  "VRAM left for games" then; it also names a missing model drive as such. The learned expert profile is
  kept per model, a run config that sets its own `--host` or `--port` is refused, a relative routing
  profile is a setup error, and a bare `--vision` without a picture reader is dropped.

- The chat's working line says "Checking the time" while Jarvis reads the clock; it said "Running Time now".

- The calculator works out a negative number that is not exact (`cos(pi)`, `sin(4)`) to a whole power;
  it refused it as a fractional power.

- The calculator rounds a half away from zero, as calculators do: `round(2.5)` is 3 and `round(0.125, 2)`
  is 0.13. It used Python's rounding to even, which gave 2 and 0.12.

- A plain command that needs the model after all (it failed, or its result needs wording) no longer sends
  the model a remembered conversation larger than its budget: the conversation is summarized or trimmed
  first, as for any other request.

- `open_app` builds a valid Hyprland command for a program whose command or window name holds an invisible
  character beyond Latin-1 (a zero-width space, a line separator). Such a character was escaped in a form Lua
  refuses, so the program did not open.

- Reading in parts no longer skips text full of angle brackets (HTML, XML, code). `read_file`, `list_dir`
  and `os_skill` sized each part in plain characters, but each `<` and `>` reaches the model spelled out
  in four, and the result is then cut to its cap: the cut took the line that says where the next part
  starts, so what followed was never read. Parts are now sized as they are sent. A cut `pc_shell` output
  keeps its note that it was cut, and a page that has a picture names the picture before the text, so a cut
  never takes either.

- `read_file` no longer loses most of a line longer than one part (a one-line JSON or minified file). It
  cut the line at about 2,900 characters and reported it as read; now it says which characters it gave,
  and `from_char` reads on inside the line.

- A `[boundaries.classes]` entry that sets `pc_shell` below `strong` is refused with a message that names
  what `pc_shell` takes; it named only `stop_process` before.

- A shell command's output (`pc_shell`) is now outside text of its own kind, `shell`. It was marked as a
  process listing, which `stop_process` lets through. So a remembered output (a file shown with `cat`, a page
  fetched with `curl`) did not block a later shell command in the chat, and within one request it did not
  block `stop_process`. The output also counts as file text now: a search that sends text off the
  PC afterwards needs your yes.

- With the Azure wake word, a pause after "Hey Jarvis" no longer loses the request. The keyword's own last
  quarter second started the capture, so a pause longer than `end_silence_s` ended it before the request
  was said, and it was dropped as too little speech. Now only speech after the keyword starts a request,
  and Jarvis waits up to `no_speech_timeout_s` for it, as with the built-in wake word.

- Reading an Omarchy guide in parts: each part names the guide's version, and a later part asked for
  after an Omarchy update changed the guide is refused with a note to read it again from part 1, instead
  of mixing two versions.

- A model server that answers but lists no model (Strata while its engine is down or restarting) is
  shown as `unloaded`, not as unreachable, and a wake word then loads the model.

- A pause during the start-up load, or right after a wake word, now frees the model once the load
  is over. Both loads skipped the turn-taking with a pause, so the pause's unload met a busy server and
  Jarvis stayed paused with the model loaded.

- Outside text in a tool result (a web page, a file) now fits the size planned for it: its angle
  brackets are spelled out before it is cut, not after, which could make it four times as long. A long
  request also keeps its tool results whole while they fit: the system prompt was counted twice when
  making room.

- `jarvis status`, `status --json` and the status bar say the model is loading while a load Jarvis asked
  for is under way (at start, after a resume, on a wake word). Strata reports only loaded or unloaded, so a
  2-minute load after `jarvis restart` showed `model: unloaded`. Each load request now waits as long as
  Strata may take to answer it (three engine starts of 15 minutes), the start-up load is sent even while
  Strata lists no model, a load a resume asked for stops retrying once you pause again, and a wake word during a load joins it
  instead of queueing a second load.
  A running Jarvis whose model server is down now says `server unreachable` or `file missing`, as it
  does when Jarvis is not running.

- `jarvis start` and `jarvis restart` no longer print "Failed to reset failed state of unit jarvis.service:
  Unit jarvis.service not loaded" when Jarvis was stopped: only a unit in the `failed` state is reset.
  `jarvis help` now lists the commands, as `jarvis --help` does.
- The audit log now says why a confirmation ended as no (#38). Before, the PC sleeping with the question
  open, no answer in time, a lost microphone and a spoken no all wrote the same line. Each no now carries a
  `reason` from a fixed list, and the chat's activity pane shows it. Only a clear yes approves, as before.
- A yes no longer approves a question that was hushed, paused or could not be played before it was heard
  out: that question is a no (`not_heard`), and no answer is listened for.
- A yes spoken after the PC woke from a suspend no longer answers a question asked before it. The question is
  now counted as a no, and Jarvis listens afresh (#22). A sleep also ends the follow-up window, so speech
  after waking is no longer taken as a request without the wake word, and drops a request begun after the
  wake word; speech heard before the sleep is not answered either (#22).
- Your Voxtype dictation starting while Jarvis is capturing a request now drops that request: before, what you
  dictated could be transcribed and answered as a request. Jarvis stops capturing, says nothing, records one
  `wake_ignored` event and never touches Voxtype's recording (#3). A pause that lands after the last
  frame of a reply's follow-up window was read, and before the request heard in it is taken, no longer lets
  that request through (#11).
- `jarvis pause`, `resume` and every other stop of the microphone, and a restart of the Voxtype status
  follower, no longer leak the capture's pipe (#32). A stop waits at most half a second for the reader of a
  capture whose command left a child holding the pipe, and keeps that pipe instead of closing it under the
  reader; a stop that lands while a start is under way no longer closes the new capture's pipe; and a
  status line that cannot be handled ends the Voxtype command instead of waiting for it for ever. The
  tests now fail on any warning, so an unclosed pipe or file shows up in CI.
- The chat no longer shows a reply twice for a moment: the draft is gone before the whole reply
  appears.
- Web research is safer and steadier. Text a browser hides (the `hidden` attribute, `aria-hidden`, and
  inline `display:none`, `visibility:hidden`, `opacity:0` or `font-size:0`) no longer reaches the model, a page
  with more than 20,000 elements is read from its start so it cannot hold up a request, the weather and
  Reddit archive answers must arrive within 15 seconds, the SearXNG container is limited to 200 processes, and
  the documented command now creates its `.env` file readable only by you. After Spotify says "too many
  requests", Jarvis sends nothing to Spotify until the wait it asked for is over.
- Voice and speech to text, from a practices audit: the check that asks whether a sentence would wake Jarvis
  itself now low-pass filters before it drops Kokoro's and Piper's speech to 16 kHz, so sounds above 8 kHz
  no longer fold into the band; a sentence of more than 510 phonemes is split between words and all of it
  is spoken, instead of cut mid-word; Kokoro refuses a model file it cannot run when it loads, not at the
  first sentence, and accepts the older build's `tokens` input; Voxtype runs quietly and keeps no audio of a
  failed transcription from Jarvis's runs; and Jarvis waits as long as Strata's `Retry-After` says while it loads the model at start.
- `jarvis chat` could end with a `NoMatches` traceback when it was closed: a timer that redraws the
  window, reads the log or draws the toolbar could fire after the window's parts were taken down.
- In `jarvis chat`, a request from the log without a time no longer ends in a lone "·", a reply that
  starts with a heading no longer leaves its `●` on a line of its own, the details after a step's name are
  no longer bold, and the transcript fills the window's width instead of stopping six columns short.
- A web page read a second time in a session (or one much like a page read before) came back as "no
  readable text": trafilatura's duplicate check remembers text across calls. It is off now.
- A request that reaches its step limit no longer ends with "That needed too many steps, so I stopped.":
  its last model call gets no tools and answers from what the earlier steps found. Research questions
  asked by voice that kept searching and re-reading pages now get an answer.
- `docs/configuration.md` warns that its echo-cancel setup broke the PC's sound output when it was applied
  on 2026-11-21, and says how to undo it.
- Asked the time, Jarvis says only the time, and asked the date, only the date: the time tool no longer
  hands the model both, and the core prompt tells it to answer only what was asked.
- The check that Jarvis does not claim an action no tool did now also catches "I set the volume to
  thirty", "I've lowered the volume", "I muted it", "The volume is now at 20" and "Sure — I muted it".
  A question that asks ("Shall I put it on shuffle?", "Muted, or just quieter?") is not a claim, but
  "Done, anything else?" still is.

[Unreleased]: https://github.com/NecturaLabs/Jarvis/commits/dev
