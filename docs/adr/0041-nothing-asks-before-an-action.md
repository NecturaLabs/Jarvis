# ADR: Nothing asks before an action

**Status:** accepted; amended 2026-12-03 (below): a serious call from the microphone is refused while other audio plays when PC audio is not listened to (withdrawn by [ADR 0056](0056-no-refusal-without-an-echo-check.md), 2026-12-10); amended by [ADR 0042](0042-outside-text-steers-no-side-effect.md) (2026-12-03): a side effect that outside text steered is refused; amended by [ADR 0061](0061-testers-run-jarvis-on-their-own-computer.md) (2026-12-12): the tester build asks before each command
**Date:** 2026-12-02
**Amends:** [ADR 0002](0002-typed-operation-policy.md), [ADR 0003](0003-pc-audio-is-not-the-owner.md),
[ADR 0009](0009-lookups-without-a-yes-and-searxng-idle.md), [ADR 0016](0016-headless-browser.md),
[ADR 0023](0023-acp-front-end.md), [ADR 0025](0025-workspace-folder.md),
[ADR 0026](0026-ask-the-owner-never-consent.md), [ADR 0031](0031-pc-audio-authority.md),
[ADR 0033](0033-serious-actions-and-coding-commands.md)

## Context and problem statement

Jarvis asked the owner before many actions: a spoken or typed yes for a `confirm` tool, the confirm key
for a `strong` one, a yes for any side effect once outside text was in the conversation, and a yes for
every serious call. On 2026-12-02 the owner turned that off with `boundaries.bypass_consent`, then found
the questions still spoiling conversations and asked for all of it to go: "get rid of it". Asked whether
anyone should still be asked, the owner chose "Never ask anyone": no confirmation code path at all, PC
audio included.

The product rule in `AGENTS.md` names "confirmation bound to one exact action" among the boundaries
enforced in code. The owner's decision overrules that part of the rule; the rest stands.

## Considered options

1. Remove every question and the confirm key; keep the refusals that never asked.
2. Keep the machinery and leave `bypass_consent` on (step one, landed the same day).
3. Remove the questions for the owner only, and keep asking for requests heard in PC audio.

## Decision outcome

Chosen option: 1, because the owner asked for no confirmation path at all, and dead code that once
asked is code a later change could wake.

- **Classes.** A tool is `safe` (on, as every tool ships) or `deny` (off, never offered). `confirm` and
  `strong` are gone. The config migration (schema 2 to 3) drops a class set to either, so that tool runs
  as shipped, and keeps `deny`.
- **Settings.** `boundaries.bypass_consent`, `boundaries.bypass_floor`, `audio.confirm_window_s`,
  `audio.confirm_key_s`, `audio.pc_audio_grant_s` and `audio.confirm_blocks_on_pc_speech` are gone; the
  migration drops them with a note. `jarvis consent` and `jarvis confirm`, the confirm key, the chat's
  question panel and the ACP permission request are removed.
- **What still refuses.** A tool set to `deny`. A request heard in PC audio without the owner's grant
  (ADR 0031): it may look things up and changes nothing. A request heard in PC audio under the grant
  runs no shell command (`pc_shell`, `run_command`), and neither does a microphone request PC audio
  played over (#86): the confirm key was the only thing between them and the shell, and a quiet upload
  is not serious. A serious call (ADR 0033) heard in PC audio,
  made while PC audio had just played (#86), or made by a scheduled job: refused, since nothing can ask
  and the caller may not be the owner. A shell command the owner did not say. Every file, web and
  boundary check that refused before still refuses. A refusal is never a question.
- **Provenance stays.** Outside text still reaches the model wrapped as data, a serious call is still
  marked as such in the audit log, and the action rate limit still counts every side effect.
- **Pastes.** A paste of any length is the owner's own words; `Origin.PASTE` is gone.
- **Kept.** `ask_owner` (ADR 0026) puts a choice to the owner and never approves anything; `jarvis memory
  forget --yes` is the owner's own terminal command.

## Consequences

- **Good:** no question interrupts a conversation; one decision path (`run` or `deny`) is easier to read
  and test; about four thousand lines of asking code and tests are gone.
- **Bad:** an instruction planted in outside text (a page, a file, a song title, a transcript) can now
  steer a side effect the model makes, within the boundaries: write a file in the write roots, send words
  off the PC, act in the browser, change a memory. Only the owner's `deny` classes, the boundaries and
  the model's own judgement stand in its way. That includes a hidden file in the workspace (`.envrc`,
  `.vscode/tasks.json`), which another program may act on when the owner opens the folder, and the
  PC-audio grant itself, which the owner's own request gives without a key (it is still refused after
  fresh outside text and for anyone but the owner). It also includes what outlives the request: a
  note, the owner's details or the persona, all written into the system prompt, a memory, and a
  repeating scheduled job; the action rate limit is the only brake on how many. A paste is the owner's
  words, so a pasted instruction can drive even a shell command or an address to open. Requests heard
  in PC audio under the grant may write files too, hidden names in the workspace included, and one
  without the grant may still read a file and then search the web with words from it, since neither
  is a side effect. `run_command` (coding mode) is not refused after outside text, unlike `pc_shell`:
  it runs in a sandbox that holds only the project folder, though it shares the network.
- **The echo check is off by default.** A request the speakers played that the microphone took for the
  owner's is caught only by the echo check (#86), which compares against the PC audio Jarvis hears and
  so works only with `audio.listen_to_pc` on. With it off (the default), a serious call from such a
  request runs; before, it was asked about. (An amendment of 2026-12-03, below, refused it while other audio played; withdrawn by [ADR 0056](0056-no-refusal-without-an-echo-check.md).)
- **Scheduled jobs.** A scheduled request runs unasked like any other, and its serious calls are
  refused; adding one tells the model so, so it can tell the owner.

## Related

- ADR 0033, linked: its serious check stays, as a refusal where no owner can be sure
- ADR 0031, linked: the PC-audio grant is unchanged; without it a caller changes nothing
- `packages/jarvis/src/jarvis/policy.py`, `packages/jarvis/src/jarvis/agent/`, `packages/jarvis/src/jarvis/config_migrate.py`, `docs/reference/agent-and-policy.md`

## Amendment (2026-12-03): a serious call over other audio, with no echo check

**Withdrawn 2026-12-10 by [ADR 0056](0056-no-refusal-without-an-echo-check.md); kept as history.**

The echo note above left a gap: with `audio.listen_to_pc` off, nothing could tell a caller's voice from the
speakers from the owner's, so a serious call from the microphone ran even while a call or a video played.
Now it is refused when another program plays audio (`media_playing`) or that cannot be told, and PC audio is
not listened to (#114). The refusal is a statement that names the cause ("other audio is playing, or I can't tell;
pause it and ask again"), never a question. Nothing else changes: a call that is not serious runs, and with
`audio.listen_to_pc` on the echo check decides as before.

The mark is its own (`Hooks.unchecked_audio`, `Request.unchecked_audio`, audit field `unchecked_audio`), not
`pc_overlap`: `pc_overlap` also makes playlist changes refuse (`spotify.playlist_changes_by_others` off, #99)
and the shell tools and `chat_hand_off` refuse, and music playing must not stop "add this song to my
playlist" or a plain shell request. Only the serious refusal reads `unchecked_audio`. Bad: with music playing
and PC audio not listened to, the owner must pause it before a serious request (or use the chat), even when
nobody else is speaking; turning `audio.listen_to_pc` on removes this, since the echo check then decides.

Jarvis reads `media_playing` twice, each reading on its own thread so a slow PipeWire (`pw-dump` waits up to
5 s) holds up neither the chime nor the transcription: at the wake word (also at a barge-in's own wake word)
and as the capture ends, and the request is marked when either is true, failed or unfinished (fail closed).
The first catches a short clip ("power off" from a video) whose stream is idle by the end of the request.
Limits: a clip that began and ended entirely between the two readings, or before the wake word and not
heard by it, is not seen; and audio Jarvis started itself (a song from `spotify_play`) counts, so the owner's
next serious request is refused until it is paused. The spoken line does not claim audio plays when
that is unknown.
