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

A bug is a vulnerability when it crosses a security boundary: something untrusted, such as speech heard in PC
audio, text from the web, a file or Spotify metadata, causes an action the owner did not confirm, or gains
access or control it should not have. Examples: bypassing the policy engine or a confirmation, an action that
runs without its spoken yes, a confirmation bound to a different action than the one asked, a Spotify or
Strata credential readable by another user or sent off the machine, or a request that leaves this PC for a
host that is not a local one. Code that could be more robust without crossing a boundary is a normal bug, for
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

Jarvis has no tagged release yet: the current `main` and `dev` branches are supported. Once releases start, the
latest release and `dev` are.

## Scope

Of particular interest: anything that lets speech, outside text or Spotify metadata cause an action the owner
did not confirm. What exists today and what is in scope:

- **Whose speech is whose.** Speech from the microphone is the owner's. Speech heard in PC audio (a call, a
  video) is someone else's: it is only listened to when the owner turns `listen_to_pc` on, its side effects
  need the owner's spoken yes, and it stays out of the owner's conversation history. Everything in this
  list that asks for a yes asks with `boundaries.bypass_consent = false`, the default of a new install.
  With `true` (the owner's choice; a config from before schema 2 keeps it), nothing is asked: such
  actions run, serious ones and `strong` ones included, and are audited as bypassed (since 2026-12-02;
  `boundaries.bypass_floor` is no longer read). A serious call from a microphone request that came while
  PC audio played is refused instead. That is configured behaviour, not a vulnerability. With
  `audio.confirm_blocks_on_pc_speech` on (the default), a yes does not count if voices were heard in PC
  audio while Jarvis waited for it. A lost answer is asked for once more, under the same rules. See
  [ADR 0003](docs/adr/0003-pc-audio-is-not-the-owner.md). Known limit: only the apps in `pc_audio_apps` are
  known as PC audio. On speakers, speech from another app that reaches the microphone is heard as the owner's;
  headphones or PipeWire echo cancellation ([docs/configuration.md](docs/configuration.md), "Speakers and
  other apps' speech") close that gap.
- **Outside text is data.** Song, artist and playlist names from Spotify, web pages and files are wrapped as
  data and marked with their origin; while such text is in a request, every side-effecting operation needs a
  spoken yes. While text from a file is in the conversation, so does every operation that sends words off the
  PC (a web or Reddit search, a place for the weather or the time), so a file cannot be carried out in a search.
  While Jarvis asks first, chat pastes over 200 characters in all count as outside data too, also when a
  request is brought back with ↑. Forgetting the conversation, or its expiry after the idle time, also
  forgets the addresses its searches returned, so a page from before can no longer be read, by a PC-audio
  request either.
- **Files.** Jarvis reads only inside `files.read_roots` and writes only inside `files.write_roots`, each
  path resolved through its links before the check and then opened one folder at a time without following
  a link, so a folder swapped for a link after the check is refused. A file under home with a second hard
  link is not read or added to. Keys, tokens, password stores, shell history,
  cookie stores, browser profiles and Jarvis's own state are never read or written, and hidden files
  directly under home are read only where `files.hidden_allow` opens them. A write asks first (unless
  `boundaries.bypass_consent` is on), names the resolved path (control characters shown as marks), the
  folders it would make and a replaced file's size, and is refused if any of that changed before the yes,
  a replaced file swapped for another of the same size included (inode, modification and change times);
  a replace keeps the old file's read and write permissions. It never writes a hidden file or makes one
  executable.
- **The chat window** (`jarvis chat`) shows outside text, such as Spotify names and PC speech, as plain
  characters only: control characters are removed and long text is cut (`activity.py`).
- **Policy and confirmation.** Operations are typed with validated arguments and default deny; unknown
  operations are refused. A confirmation is bound to the hash of one exact action and starts only after
  Jarvis has finished speaking. Anything but a clear yes is a no, and after one no in a request the owner is
  not asked again. At most `boundaries.max_actions` (30) side-effecting actions run in any 10 minutes, voice
  and chat together, even with consent bypassed; only actions that run count, so declining cannot use up the
  cap. Every request, decision and result is written to `audit.jsonl` (mode 0600, 5 MiB plus five rotated
  copies); what a write puts in a file is kept there only as its length and SHA-256. A `strong` action
  waits for the confirm key (`jarvis confirm`, bound to a key): one
  press allows the one action asked about, once, within `audio.confirm_key_s`, and only through the voice
  service's control socket (mode 0600, same user only). A spoken yes or the consent bypass never stands in
  for it. A press from a program Jarvis started is refused as a best effort only: any program running as
  the owner can run `jarvis confirm`, so the key guards against the model, not against code already
  running on the owner's account.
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
container), the PC operations, the chat window, `jarvis acp` and the plugins' skills included; `docs/plan.md`
says what is built.
[AGENTS.md](AGENTS.md) ("Boundaries") lists the security-sensitive code.
