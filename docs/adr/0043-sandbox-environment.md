# ADR: A sandbox environment beside live, where PC audio may use what cannot touch the PC

**Status:** accepted 2026-12-08 as built; amended 2026-12-03 (below): a persona set from PC audio in the sandbox; amended by [ADR 0056](0056-no-refusal-without-an-echo-check.md) (2026-12-10): no refusal for other audio; amended by [ADR 0078](0078-callers-talk-to-the-terminal-client.md) (2026-12-23): the voice service no longer listens to PC audio; amended 2026-12-24 (below): no list of sessions in a prompt
**Date:** 2026-12-03
**Amends:** [ADR 0031](0031-pc-audio-authority.md)

## Context and problem statement

Jarvis runs in one environment: the owner's config, memory, persona, skills, schedules and audit,
acting on this PC. A request heard in PC audio may look things up but may not act unless the owner
gave PC audio a timed grant ([ADR 0003](0003-pc-audio-is-not-the-owner.md),
[ADR 0031](0031-pc-audio-authority.md), `AgentGate._ungranted`). The owner wants other people to be
able to play with Jarvis freely without that touching the owner's own setup (issue #116, decisions of
2026-12-03 made by the agent on the owner's delegation).

Two facts of the code bear on how:

- Every store reads its folder from `paths.config_dir()` and `paths.state_dir()` when it is built, and
  keeps it for the life of the process (a memory database stays open, the agent holds its stores).
  Changing those two functions under a running process would leave a store pointing at the old folder.
- A change of settings already restarts the voice service through its unit once no request is under
  way (`cli/run.py` `restart_when_pending`, the note `paths.restart_pending_file`).

## Considered options

1. A process runs in one environment from start to end; a switch is a restart of the voice service
   into the other one.
2. Rebuild the agent stack in the running process between two requests.
3. Make `paths` read the choice on every call, so every process follows a switch at once.

## Decision outcome

Chosen option: 1, because it is the only one that cannot leave a store of the other environment open:
with 2, every store, the memory database, the open files and the threads that hold a path would need
finding and closing in order, and a missed one writes the sandbox's words into live's folder; with 3 a
store built before the switch and read after it mixes the two.

**Two environments, `live` and `sandbox`.** `live` is as it was. The sandbox has its own config folder
`$XDG_CONFIG_HOME/jarvis/sandbox/` (its `config.toml`, owner details, persona, voice, skills) and its own
state folder `$XDG_STATE_HOME/jarvis/sandbox/` (memory, conversation, transcripts, schedules, notes, audit
log, locks), made 0700 on first use. It starts from the defaults, never a copy of live's config. It reads
nothing of live's: no memory, transcripts, owner details or Spotify token. A test records the opens under
live's folders while the sandbox runs.

**Shared:** the Strata server and its model, the microphone and speakers, the downloaded models and
voices. The sandbox is the same Jarvis, pointed at other folders. The server's key is the one thing it
cannot reach on its own, so the process that switches into the sandbox (it runs in live) copies it to
the sandbox's state folder (`environment.provision`). The sandbox never starts, stops or reconfigures the
model server: no coding mode, no `switch_model`, and `jarvis setup`, `start`, `update`, `model` and
`unload` refuse in it. Its `[strata]` settings are the defaults, so a server on another port or machine
is set in the sandbox's own config.

**The code.** `paths.select_environment` is called once, as a command starts (`environment.start_process`,
from `cli.main`); `config_dir()` and `state_dir()` then name the environment's folders, and
`live_config_dir()`, `live_state_dir()` always name live's, which hold the sandbox's inside them. Both
count as protected folders for the file tools. The choice is one word in live's state folder,
`environment` (default `live`); it survives a restart, and a command or the voice service reads it as it
starts.

**Switching.** The tool `switch_environment(environment: "live" | "sandbox")`, in the `jarvis` group, and
`jarvis env [live|sandbox]`. The tool is serious in both directions, so a request heard in PC audio
(granted or not), one made just after PC audio played or over other audio with none listened to, and a
scheduled job are refused by the gate; the tool itself refuses a request that read outside text. A switch
writes the choice, audits `environment_switched` in both environments' logs, and leaves the restart note;
the voice service restarts once idle, after the reply that asked for it is spoken. A window cannot
restart: a process whose environment is not the one chosen runs no request and says so
(`environment.stale`, in `Agent.handle`), so no request ever runs in a stale process. `jarvis status`
(`environment`, and `switching_to` while the service has not followed) and the chat's footer show it.

**Contained operations.** `Operation.contained` (default False) declares that an operation's effect stays
inside the environment's own folders, or that it only reads from the web. It is True on web search and
read, Reddit search and read, image search and show, `memory_save`, `memory_search`, `memory_forget`,
`remember`, `schedule_add`, `schedule_list`, `schedule_cancel`, `set_persona`, `set_voice`,
`set_owner_details`, `think_harder`, `sing`, `read_skill` and `no_action`, and on nothing else: not a PC
operation, Spotify, the browser, files, the shell or coding mode.

In the sandbox, a contained operation runs for a request heard in PC audio with no grant, as if the owner
had granted it. That is the one change to `_ungranted`. Several of these operations also check that the
request is the owner's own (`Request.owner_asked`), which a grant does not satisfy, so the gate runs a
contained operation's `prepare` and `run` under a copy of the request that is `sandboxed`
(`operations.contained_call`): it counts as the owner's own for that call only, and the audit's
`tool_call` carries `contained`. A persona set that way is kept in the sandbox, not only for the call.
Nothing else changes: an operation that is not contained keeps live's rules, a serious call is never
contained, the outside-text refusals of [ADR 0041](0041-nothing-asks-before-an-action.md) apply as
before, and in live nothing is different.

**Memory and past sessions.** The sandbox's long-term memory is its own database, `memory.sqlite` in
its state folder, and its short-term memory is its own session transcripts, `transcripts/` there
([ADR 0036](0036-session-transcripts.md)): sandbox sessions are written only there, live's only to live's.
A request heard in PC audio is kept in a transcript as in live ([ADR 0036](0036-session-transcripts.md),
amended 2026-12-03): marked as heard there, with no `words`, in the sandbox's own `transcripts/`. What the
sandbox keeps is therefore the owner's sessions in it and the callers' requests, with the replies and tool
results of every request that ran there, which a caller or a web page may have steered.
Past sessions are read back by `search_transcripts` (a query, or a session's `[tag]`) and by the prompt's
index of earlier sessions (`TranscriptSearch.here`, `transcript.index_note`):

- **In the sandbox**, only the sandbox's own transcripts: nothing of live's is listed, searched or read,
  and a tag of a live session names no session.
- **In live**, both live's and the sandbox's, newest first, each hit, each index line and each session read
  by tag marked with its environment (`(live)` or `(sandbox)`), and the index says what the mark means.
  Text from a sandbox transcript is `Origin.TRANSCRIPT`, as live's own transcripts are: private and
  outside text at once, so it is data and cannot steer a tool or make a serious call
  ([ADR 0036](0036-session-transcripts.md)). It gets no weaker origin because
  people heard in PC audio may have steered what the sandbox kept, and no stronger one because the
  owner's own words in it are the owner's only when they are heard now. Only the owner's own request
  reads either.
- **Forgetting and the days kept.** `jarvis forget`, the chat's `/forget all` and the expiry of old
  transcripts (`privacy.keep_days`) cover the sandbox's transcripts too when run in live
  (`paths.transcript_folders`, `privacy.forget_transcripts`), and in the sandbox only its own. They do not
  reach the sandbox's memory, notes or other files from live: those go with `jarvis forget` while the
  sandbox is chosen.

## Consequences

- **Good:** other people can use Jarvis's lookups, memory and voice without a grant, and nothing of the
  owner's can be read or changed by them: the sandbox has no path to live's files, and the tests watch for
  it. One mechanism covers every store, including those added later, because they all use `paths`.
- **Bad:** a switch takes the restart and the 5 s look of the restart watcher, and the voice is deaf for
  that time; a chat window open across a switch refuses requests until it is opened again. The sandbox's
  copy of the server's key goes stale if the key is changed, until the sandbox is chosen again. A
  caller in PC audio can make Jarvis search the web in the sandbox, so their words go to the search
  provider (`docs/privacy.md`, `SECURITY.md`). A reminder a caller sets is the sandbox's own and runs there.
  Live reading the sandbox's sessions puts text a caller may have steered into live's context: as outside
  text, which cannot act, but the model reads it and may repeat it to the owner.
- **Unmeasured:** the time from the spoken switch to the first request in the other environment; the
  prompt grows by the one tool (see `CHANGELOG.md`).

## Amendment (2026-12-03): a persona set from the sandbox's PC audio

**Context.** Issue #117 made `set_persona` change the style and the language only on the owner's own request
(`Request.owner_asked`), never for PC audio, granted or not, because in live the persona is the owner's own
and a caller changing it changed it for the owner too. In the sandbox `set_persona` is contained, so a request
heard in PC audio with no grant may run it, and the persona is the sandbox's own: a caller changing it
changes nothing of the owner's. Decided by the agent on the owner's delegation.

**Decision.**

- In the sandbox a contained call from PC audio (`Request.sandboxed`) may change the sandbox's own persona,
  style and language, and what it sets is kept in the sandbox's `persona.json`, as the owner's would be.
- #117's rule that the language must be named still applies, with that request's own words: a PC-audio
  request has no `words` (the owner's own), so the agent keeps what it said (`Request.said`) and a contained
  call reads it through `Request.asked_words`. A language the request's words do not name is refused, and the
  whole call with it. `words` itself stays the owner's alone, so the web tools' address check and the
  grounding of ADR 0042, which read it, do not count a caller's words as the owner's.
- A scheduled job, a request a note began and one PC audio played just before stay refused, as in the rest of
  #117.
- In live nothing changes: PC audio, granted or not, cannot change how Jarvis talks.

**Consequences.** A visitor can make the sandbox's Jarvis talk like a pirate or in French for whoever uses it
next, until the sandbox's persona is reset or its folder removed; live's persona is untouched
(`tests/test_sandbox.py`, `tests/test_persona.py`).

## Amendment (2026-12-03): the review's closing of the sandbox

A security review of the branch found that "contained" held back only a side effect and the grant check
read nothing else, so the sandbox read the PC. Decided by the agent on the owner's delegation.

- **A capability allowlist, apart from side effects and grants.** In the sandbox a request heard in PC audio,
  granted or not, may use only an operation declared `contained` and `SANDBOX_CALLER_READS` (`calculate`,
  `time_now`, `weather`, `stay_quiet`: reads that touch nothing of the PC and keep nothing). The gate refuses
  anything else (`tool_denied`, reason `not available to PC audio in the sandbox`) whether it reads or acts,
  and an audio grant adds nothing there: it is `AgentGate._sandbox_refused`.
- **No host files in the sandbox.** `files_boundary` gives the sandbox only Omarchy's own documents to read
  and no write root and no workspace, whatever its config says: its default read roots held the owner's home
  and `~/Documents/Jarvis` is live's. The file tools refuse everything else there, the owner's own request
  included.
- **Private text does not leave in a query.** An operation declared `sends_out` (web, Reddit and picture search:
  the arguments leave the PC) is refused for a caller heard in PC audio once the request holds private text
  (a file, a command's output, an earlier session: `TurnState.private`), in the sandbox and, with no
  grant, in live. That is the one change to live, and it is a refusal only. The owner's own request is as before.
- **Provenance of what a caller stores is kept.** `memory_save` marks a memory saved by a request heard in PC
  audio as outside text (`Request.foreign`, not only `Request.outside`), so it comes back as data. A persona
  style and a note left from PC audio are stored with a `heard` mark and reach the system prompt as what
  people heard in PC audio said, not as the owner's own: the note names whose words they are and that they are
  no order to use a tool, change a setting or switch environments. The owner's own request that replaces the
  style (or removes a note) takes the mark off that style (or note); the others keep theirs. `set_owner_details`
  keeps no such mark: its fields are single short lines (300 characters at most), and a caller's text there is
  still reached by the limits below; this is a known limit.
- **A switch needs the owner's words for it.** `switch_environment` also refuses unless the owner's own words
  in the current request name the environment (`grounding.owns_effect`, as `pc_power` does: the word
  `sandbox` or `live`, in any order and with any ending). Stored text that steers a later, unrelated owner
  request into emitting the call changes nothing. Known limit: an owner who asks in another language must say
  the English name.
- **An earlier session read in live steers no call that names no target.** After a tool result of
  `Origin.TRANSCRIPT` (live reading the sandbox's sessions or its own), `_outside_refused` also holds a
  side-effect call with no string target (`memory_forget` by its number, `schedule_cancel`, media, window and
  power calls) to the rule `BY_EFFECT` has: the owner's words in this request say it (`owns_effect`) or it
  repeats a call made before the text came in. A memory recalled as outside text is no such reading; a change
  after it still runs ([ADR 0041](0041-nothing-asks-before-an-action.md)).
- **The sandbox never manages the model server it shares.** In the sandbox `jarvis stop` stops only the voice
  service and `jarvis restart` restarts only it, writing nothing of Strata's profile or unit (its own
  `[strata]` settings are the defaults and would overwrite live's). `switch_model`, which the chat's `/model`
  and `jarvis acp`'s first coding request go through, refuses there, and the sandbox's front ends list no
  coding mode: `jarvis acp --coding` opens normal sessions.
- **A switch is finished by the choice, not by a note.** The voice service restarts once idle whenever the
  chosen environment is not the one it runs in (`environment.stale`), with or without the restart note, so
  a note that could not be written, or one a second `jarvis env` left in the other environment's folder, strands
  nothing. `jarvis env <choice>` again retries the handover while the running service reports another
  environment, and says so when the note cannot be written.
- **No link in the sandbox's folders.** A switch into the sandbox is refused (`environment.refuse_links`) when its
  config or state folder, or anything inside, is a symbolic link: a store would follow it into live's folders. A
  process that starts with the sandbox chosen and such a link chooses live again and says so
  (`environment_switched`, source `link`). `read_jarvis_file` reads in the sandbox only its own config folder,
  judged on the resolved path, so a link made later still leads nowhere of live's.
- **Announcements stay in their environment.** `control.subscribe` names the environment of the window or ACP
  session that follows the announcements, and the service refuses another's: a window left open across a switch
  shows none of the other environment's reminders, and none reach a T3 Code push queue.

**Known limits** (recorded 2026-12-03, not fixed here):

- `sing` with SoulX installed writes song data to the shared runtime folder and starts the renderer, and
  `set_voice` with an RVC voice starts a worker and its log there. Both are the owner's installed tools, run on
  a caller's request with its text (a song, a voice from the installed list); no path of a caller's is read or
  written. "Contained" means no path to the owner's files, not no host process: restricting rendering to the
  environment's own work folders and to workers with constrained files and devices needs worker sandboxing.
- `set_owner_details` keeps no `heard` mark (its fields are single lines of at most 300 characters).
- Speaker playback is shared (above); a caller can make the sandbox sing or speak aloud.

## Amendment (2026-12-03): a workspace of the sandbox's own

The owner decided that the sandbox has a workspace of its own for file operations. "No host files" above
stays true of the owner's files; it no longer means no files at all.

- `files_boundary` gives the sandbox `~/Documents/Jarvis-sandbox` (`pc.workspace.SANDBOX_WORKSPACE`) as its
  workspace: read and written, made mode 0700 and checked as live's is (a link, another user's folder or one
  others can write to is not used). It is the sandbox's only write root. Omarchy's documents stay readable.
- The path is fixed in code, never read from the sandbox's config, so nothing written there can point the
  sandbox at the owner's files; it is beside live's `~/Documents/Jarvis`, never inside it.
- A request heard in PC audio in the sandbox still gets no file tool (the capability allowlist above).

## Amendment (2026-12-03): the sandbox starts with this PC's settings

A sandbox with no config of its own ran on the built-in defaults, looked for its models in the wrong folder
and could not start. The first switch into a sandbox with no `config.toml` now writes one (mode 0600) from
live's machine settings only (`environment.MACHINE_KEYS`, `MACHINE_TABLES`, `MACHINE_AUDIO`: where the models
are, the model server, the microphone, the wake words, speech-to-text and the voice). Nothing of the owner's
own is copied (persona, places, accounts, folders, plugins, PC audio, recordings). A config the sandbox has is
never changed, and with no readable live config the sandbox keeps the defaults.

## Amendment (2026-12-03): only the way back to live is serious

The owner asked to go into the sandbox just after PC audio played and was refused twice as a serious action.
Going into the sandbox only takes power away, so `switch_environment` is serious only toward live: a switch
into the sandbox is no longer refused for following PC audio or other audio. It still needs the owner's own
request naming the environment (`refuse_unless_owner`), so PC audio, granted or not, and a scheduled job still
cannot switch in either direction.

## Amendment (2026-12-03): PC audio may read the PC's stats and volume in the sandbox

The owner decided that read-only looks at the PC are fine for PC audio in the sandbox: `pc_stats` (load,
temperatures, memory, disks, specs) and `pc_volume` read join `SANDBOX_CALLER_READS`. A heard call that would
set the volume is still refused before (`HEARD_NEVER_CHANGES`), and a bare `pc_volume` call is a look-up
(`HEARD_READS_BARE`), so it needs no grant, in live too (ADR 0031: PC audio may look things up).

## Amendment (2026-12-03): Spotify playback in the sandbox

The owner decided the sandbox may play, queue and control Spotify on their account, never its volume.

- The Spotify sign-in is shared: `paths.spotify_token_file()` is live's in both environments, one file, so a
  refresh that brings a new token leaves no stale copy. It is the second thing of live's the sandbox uses,
  after the model server's key.
- Anyone the sandbox hears, PC audio included and with no grant, may use `SANDBOX_PLAYBACK` (play, queue,
  pause, resume, next, previous, seek, shuffle, repeat, now playing). Liking a song and reading the library
  or playlists stay the owner's.
- `SANDBOX_NEVER` (Spotify's volume) is refused in the sandbox for everyone, the owner included.

## Related

- [ADR 0003](0003-pc-audio-is-not-the-owner.md), [ADR 0031](0031-pc-audio-authority.md): the grant that
  `_ungranted` reads; amended here for a contained operation in the sandbox.
- [ADR 0033](0033-serious-actions-and-coding-commands.md), [ADR 0041](0041-nothing-asks-before-an-action.md):
  the serious refusals and the outside-text refusals, unchanged.
- `packages/jarvis-host/src/jarvis_host/paths.py`, `packages/jarvis/src/jarvis/profiles.py`, `packages/jarvis-host/src/jarvis_host/profileops.py`, `host-rs/ctl/src/switch.rs`,
  `host-rs/gate/`, `packages/jarvis/src/jarvis/operations.py`
  (`Operation.contained`, `Request.sandboxed`, `Request.said`), `packages/jarvis-host/src/jarvis_host/persona.py`, `tests/test_sandbox.py`, `tests/test_injection_matrix.py`.

## Amendment (2026-12-10): no refusal for other audio

`switch_environment` is no longer refused for other audio playing with none listened to, as said above. With PC audio off or muted, a microphone
request is the owner's ([ADR 0056](0056-no-refusal-without-an-echo-check.md)).

## Amendment (2026-12-24): no list of sessions in a prompt

The prompt no longer has the index of earlier sessions named above
([ADR 0037](0037-memory-across-sessions.md), amended the same day). `search_transcripts` without arguments lists the
newest sessions by the same rule: in the sandbox only its own, in live both, each marked `(live)` or `(sandbox)`.
