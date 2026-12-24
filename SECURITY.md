# Security policy

Jarvis acts on your PC and accounts by voice, so security issues matter. The voice runs locally; nothing is
sent to a hosted model. What Jarvis stores and the one outside service it talks to are in
[docs/privacy.md](docs/privacy.md).

## Reporting a vulnerability

Report security problems privately, never in a public issue or pull request:

- on GitHub, through private vulnerability reporting:
  <https://github.com/NecturaLabs/Jarvis/security/advisories/new> (**Security → Report a
  vulnerability**), or
- by e-mail to support@necturalabs.com, with "Security" in the subject.

Say what is affected, the version or commit, how to reproduce it and what an attacker gains. Never include
real tokens (Spotify or Strata), recordings or personal data; redact them from logs.

## What counts as a vulnerability

A bug is a vulnerability when it crosses a security boundary that code enforces: something untrusted, such as
speech heard in PC audio, text from the web, a file or Spotify metadata, gets an action past a refusal, or
gains access or control it should not have. Examples: bypassing the policy engine or a tool the owner switched
off, a request heard in PC audio that changes something without the owner's grant, a serious action run for
a caller, a scheduled request or one made while PC audio played, a file read or written outside its roots, a
Spotify or Strata credential readable by another user or sent off the machine, or a request that leaves this
PC for a host that is not a local one. Code that could be more robust without crossing a boundary is a normal bug, for
example a misheard command that the owner can see in the audit log, or a crash: report it in the
[bug form](https://github.com/NecturaLabs/Jarvis/issues/new/choose).

## Research in good faith

Test only your own computer and accounts, or ones you have permission to test. Do not play audio into
anyone else's room or call. Avoid privacy violations, data destruction and service disruption, including to
Spotify. Do not exploit a problem beyond what shows it, and give us the time described below before
publishing.

## What happens next

1. We acknowledge the report within 7 days.
2. We confirm or rule out the vulnerability and tell you which, within 14 days of the report where we can.
3. We fix it privately in a GitHub security advisory for this repository, asking GitHub for a CVE when the
   issue affects a released version.
4. We publish the fix, then the advisory (GHSA, and the CVE where one was issued). The release notes list the
   fix under Security, and the advisory and notes credit you unless you ask us not to.

We follow coordinated disclosure: please keep the details private until the advisory is published, or for 90
days from your report if that comes first. If a fix needs longer, we agree a date with you.

## Supported versions

Jarvis has no tagged release yet: only the current `dev` branch is supported. Once releases start, the
latest release and `dev` are.

## Scope

Of particular interest: anything that lets speech, outside text or Spotify metadata get an action past a
refusal. Jarvis asks nothing before an action ([ADR 0041](docs/adr/0041-nothing-asks-before-an-action.md)),
so outside text that steers the model into an action the boundaries allow (a browser click, a memory
changed, a note reworded from a page) is a known, accepted risk, not a vulnerability, except where a
refusal below says otherwise. What exists today and what is in scope:

- **Whose speech is whose.** Speech from the microphone is the owner's. Speech heard in PC audio (a call, a
  video) is someone else's: it is only listened to when the owner turns `listen_to_pc` on, it changes
  nothing unless the owner granted PC audio authority, it may never make a serious call (a power change, a
  scheduled request, a change to memory), run a shell command or change how Jarvis talks (`set_persona`),
  granted or not, and it stays out of the owner's conversation history. A reply language changes only when
  the owner's own words name it. A serious call or a shell command from a microphone request that came while
  PC audio played (checked with `listen_to_pc` on), and a serious call from a scheduled request, are
  refused too. With `listen_to_pc` off, or PC audio muted, there is no echo check, and nothing is refused for
  other audio playing: a microphone request is the owner's, and a voice from the speakers that says the wake
  word is obeyed, a serious call included ([ADR 0056](docs/adr/0056-no-refusal-without-an-echo-check.md)). See [ADR 0003](docs/adr/0003-pc-audio-is-not-the-owner.md) and
  [ADR 0031](docs/adr/0031-pc-audio-authority.md). Known limit: only the apps in `pc_audio_apps` are
  known as PC audio. On speakers, speech from another app that reaches the microphone is heard as the owner's;
  headphones or PipeWire echo cancellation ([docs/configuration.md](docs/configuration.md), "Speakers and
  other apps' speech") close that gap.
- **The sandbox.** [ADR 0043](docs/adr/0043-sandbox-environment.md): a second environment with its own
  config and state folders, switched to only by the owner's own request (never PC audio, granted or not,
  a scheduled job, a request made just after PC audio played or one that read outside text). In it, a
  request heard in PC audio, granted or not, may run only the operations declared `contained`, which change
  only the sandbox's own files or read the web, and four reads that touch nothing of the PC; the gate refuses
  everything else, read-only tools included, and every serious call. The sandbox's file tools reach none of
  the owner's files. A search never carries private text (a file, a command's output) for a caller heard in
  PC audio, in live too. What a caller stores is marked as theirs and reaches a later request as data
  or as their words, never as the owner's; a switch needs the owner's own words naming the environment. The sandbox never stops, restarts or reconfigures
  the shared model server, holds no link into live's folders, and its announcements do not cross to live's windows.
  Known limit: `sing` and `set_voice` start the owner's installed audio workers there. Accepted: a caller's words reach the web tools in the sandbox, so they go to the search provider.
  In scope: any way for the sandbox to read or write a file of live's, for a contained operation to act
  on the PC, or for anyone but the owner's own request to switch.
- **Outside text is data.** Song, artist and playlist names from Spotify, web pages and files are wrapped as
  data and marked with their origin, and the audit log marks a call made while such text was in the
  conversation. The host restricts shell commands and stopping a program to the
  owner's own words. A chat paste is the owner's own words. Forgetting the conversation, or its expiry
  after the idle time, also forgets the addresses its searches returned, so a page from before can no longer
  be read, by a PC-audio request either.
- **A call outside text steered is refused in code.** Once a request has read outside text (a page, a file,
  command output, a skill, Spotify, PC audio, a shared picture), a side-effecting call is refused when a
  string argument that says what it acts on (a path, an address, a name, a text to keep) was taken from that
  text and is not in the owner's words of the request, and power and volume calls are refused unless the owner's
  request ran the same action before the text came in or the owner said it (the number with its sign, every
  word of the action, the name of a switch such as mute). Spotify's own volume may also go up or down by at most 30
  points after a look at Spotify alone, in the owner's own request, when its text holds none of the call's numbers.
  A request set for later (a scheduled `do` job) runs
  after outside text only when at least half its words are the owner's, a word with a short ending counting as
  the same; otherwise it is refused, as the page's when a word the owner did not say is in the outside text. A
  reminder is only compared. Words count as the owner's however they were said, so a page's order whose words
  the owner happened to say (or quoted) can run, a trade the owner chose. The check compares values, not
  phrasings; the refusal is a statement, and the audit log records it as `tool_rejected` with the argument's
  name and the origin, never the value. Listings of the PC (a file's lines, window titles, process names) count as outside text; only a path
  they printed may be written. A value the model reworded in a reminder, a note or a name (or spelled with look-alike letters of another script), a browser
  click, text from an earlier request, the text inside a shared picture and a path's folder (writes stay
  under `files.write_roots`) are not compared, and a digit you said for another reason counts as the number
  of a volume. A refusal names where the text came from, so a model may retry in other words ([ADR 0042](docs/adr/0042-outside-text-steers-no-side-effect.md)).
- **CLI commands.** A follow-up command can use earlier shell output in the same request.
  Programs can print misleading instructions. With YOLO or session approval, Jarvis can
  run a suggested command on your computer without another prompt. File and web content
  still count as outside sources even when a program prints the same text.
  See [CLI approvals](docs/reference/chat.md#input-and-approvals).
- **Files.** Jarvis reads only inside `files.read_roots` and writes only inside `files.write_roots`, each
  path resolved through its links before the check and then opened one folder at a time without following
  a link, so a folder swapped for a link after the check is refused. A file under home with a second hard
  link is not read or added to. Keys, tokens, password stores, shell history,
  cookie stores, browser profiles and Jarvis's own state are never read or written, and hidden files
  directly under home are read only where `files.hidden_allow` opens them. A write is bound to the resolved
  path, the folders it would make and a replaced file's identity, and is refused if any of that changed
  before it runs, a replaced file swapped for another of the same size included (inode, modification and
  change times); a replace keeps the old file's read and write permissions. Outside the workspace it never
  writes a hidden file, and it never makes one executable.
- **Terminals** show outside text, such as Spotify names and PC speech, as plain characters: the host's live
  log replaces control characters (`activity.py`) and the terminal client removes them
  (`cli-rs/terminal/src/text.rs`).
- **Policy.** Operations are typed with validated arguments and default deny; unknown operations are refused,
  and a tool the owner set to `deny` is never offered or run. At most `boundaries.max_actions` (30)
  side-effecting actions run in any 10 minutes, voice and chat together; only actions that run count. Every
  request, decision and result is written to `audit.jsonl` (mode 0600, 5 MiB plus five rotated copies); what a
  write puts in a file is kept there only as its length and SHA-256.
- **Spotify.** Login is OAuth Authorization Code with PKCE (S256), a validated `state` and a callback bound to
  `127.0.0.1`. There is no client secret. Tokens are kept in a mode 0600 file under `~/.local/state/jarvis/`
  and a token file that is a symbolic link, belongs to another user or is readable by others is refused.
- **Local services.** Strata listens on `127.0.0.1` and requires an API key held in a mode 0600 file. A custom
  `model.base_url` must be an `http` or `https` URL on this machine (`127.0.0.1`, `localhost` or `::1`), so a
  request and its key never leave it, and may not carry credentials. Nothing is sent to a hosted model; see
  [ADR 0005](docs/adr/0005-local-only.md).
- **Recordings.** Jarvis keeps no audio. Setting `JARVIS_DEBUG_AUDIO_DIR` saves the owner's requests (never PC
  audio) to that folder, mode 0600, for debugging; leave it unset otherwise.

Everything built is in scope, the web tools (search, page reading, the headless browser and the local SearXNG
container), the PC operations, Jarvis Web, the terminal client, `jarvis acp` and the
plugins' skills included; `docs/plan.md` says what is built.
[AGENTS.md](AGENTS.md) ("Boundaries") lists the security-sensitive code.
