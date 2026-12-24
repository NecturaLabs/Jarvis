# ADR: Let the people in a call talk to Jarvis through a fixed mode of the terminal client

**Status:** accepted; amended 2026-12-23 (below): PC audio left the voice service
**Date:** 2026-12-22
**Amends:** [ADR 0003](0003-pc-audio-is-not-the-owner.md), [ADR 0031](0031-pc-audio-authority.md), [ADR 0062](0062-cli-split-inline-tui-and-server-side-wake.md)

## Context and problem statement

The voice service can listen to what the PC plays, so that someone in a call can ask Jarvis for a song. It shares
the owner's tools, conversation and settings, so each action needs its own rule about who asked. Its list of apps
may be empty, which means everything the PC plays. The owner wants callers to have Jarvis to themselves: they
ask, it answers and does what is harmless, and nothing they say can harm the PC or the owner's accounts.

## Considered options

1. A mode of the terminal client, `jarvis --pc-audio`, fixed at the start, with a short list of tools.
2. More rules in the voice service for requests heard in PC audio.
3. The client's normal chat with a microphone that hears an app, and instructions to be careful.

## Decision outcome

Chosen option: 1. What is not offered cannot be talked out of the model. Option 2 needs a rule for every new tool, and
option 3 rests on the prompt alone.

**Off until switched on.** `[pc_audio]` in the client's settings has `enabled = false` and `apps = []`. With
either as it is, `--pc-audio` says what to set and fails. An empty list means nobody. Every account may use it,
on Linux with PipeWire.

**What is heard.** Only the playing streams of the named apps, each recorded by a recorder tied to it. A recorder's
sound counts only after PipeWire shows that nothing else feeds it. The microphone is never used, and what Jarvis
itself plays is left out. In a private PipeWire 1.6.12 on 2026-12-22, a recorder tied this way ignored an order to move to
another stream, and one without the tie moved. A recorder also ends when Jarvis is killed, through
`setpriv` of util-linux. Speech goes to the signed-in server, as it does for hands-free listening. Speech without the
wake word is dropped there. The client says so at each start, and that the people in the call should know.

**Fixed at the start.** No other mode, resumed chat, one-shot request or command leads in or out. The chat is saved as its own
kind: a normal chat never lists, resumes or reads it, and it never reads another. The keyboard scrolls, stops an
answer and quits.

**Who speaks.** Everyone in the call is one caller, never the owner. A request starts with the wake word, or follows within
10 seconds of an answer. Only speech that begins in that time counts, one answer allows one such request, and words that
repeat the answer are dropped, since a caller's microphone can send Jarvis's voice back. The model may also stay silent when the
words were not meant for it. Requests run one after another, at most three wait, and the account's limits hold.

**What a caller can do** is a list of tool names in `contracts/`: answer, calculate, time, weather, web search and
reading, and on Spotify playback, the queue, what plays now, and the names and sizes of the playlists. Three of them do
less than for the user: nobody can play the liked songs, move the music to another device, or learn the devices, the
queue or the volume. Every other tool is missing from what the model sees **and** refused when a call names it, in the
client and again in the server's Spotify route. Each argument of their tools is listed too, and one that is not is
refused. A test takes the whole catalog and fails when a new tool or argument is on neither side.

Callers may learn the time of the PC, which tells its time zone, and how many songs a playlist holds. They do not learn how
the user's account stands: a limit and when it ends, a pause, a missing sign-in and Spotify's own errors all read "That
did not work right now". Nor do they learn whether a song was in the queue before. The rules for every request hold for
theirs, such as the one against doing the same twice. The client also marks their web and Reddit look-ups as theirs, so
that the server can check them on every account.

**What the model knows.** Its own guide and nothing of the owner: no notes, memories, `AGENTS.md`, folder or account names. The
guide asks it to think about what an action does to the owner and to refuse harm. It is the second line. The list holds
even with a model that agrees to everything.

**How callers hear the answers.** Jarvis plays them as normal sound under the name `Jarvis`, and the shared screen carries
them. There is no virtual microphone.

### What Discord on Linux sends with a shared screen

Discord says that on Wayland its users "have to choose between sharing audio for their whole desktop or sharing no audio at
all" ([Discord, 2026-11-12](https://discord.com/blog/discord-linux-a-year-of-upgrades)). So a shared screen with sound
carries Jarvis's voice, together with everything else that plays.

Its Linux build 1.0.176 records each playing stream by itself, and only its own process is left out. This was read out of
the public program, without running it. A small program of our own then made the same calls against the client's player in a private PipeWire 1.6.12 on 2026-12-22. The first 30 ms of
an answer were missing, and sometimes the last 30 ms. With 200 ms of silence before and after it, nothing was. The mode adds
that silence.

The same code can also record one process alone, and that would leave Jarvis out. So the documentation asks the user to share the screen, not a window.
Discord is working on sound per app, which may change all of this.

**The voice service on the same PC** must not take a caller's voice from the speakers for the user at the microphone. So the
client holds a file in the runtime folder locked (`running` in `contracts/callers.json`) while the mode runs. The kernel
lets go of the lock when the client ends, even when it is killed. Only one client can hold it, since two would answer
every caller twice. Where the file cannot be locked within a second, or the folder is missing, the mode says why and does not start.
The voice service asks for it before it hears a request (below).

## Consequences

- **Good:** the boundary is one list, checked in two programs, and a new tool is refused until someone adds it.
- **Good:** testers get the mode too, and each account's callers reach that account alone.
- **Bad:** the released client now contains the capture of an app's sound, which ADR 0062 kept on the host.
- **Bad:** callers hear everything the PC plays while its sound is shared.
- **Bad:** the server knows that callers ask only because the client says so. A changed client is simply its user.
- **Bad:** a real call has not been tested, nor how the model handles callers who press it.

PC audio left the voice service on 2026-12-23 (below).

## Related

- [ADR 0003](0003-pc-audio-is-not-the-owner.md) and [ADR 0031](0031-pc-audio-authority.md): what the voice service does
- [ADR 0062](0062-cli-split-inline-tui-and-server-side-wake.md): its line that PC audio stays on the host ends here
- [ADR 0068](0068-one-contract-folder.md): where the list of tools lives
- `cli-rs/voice/src/audio/apps.rs`

## Amendment (2026-12-23): PC audio left the voice service

The voice service hears the microphone and nothing the PC plays. These went:

- the listener, its recorders, its own wake word and the recording of PC audio into the voice library;
- `pc_audio_listen`, with the seconds of PC audio kept in memory;
- the grant that gave callers the owner's tools, and the record of what they had opened. No setting or command gives
  them those tools. A caller's request opens, changes and stops nothing;
- `audio.listen_to_pc`, `audio.pc_audio_apps`, `audio.pc_audio_name`, `audio.pc_audio_recall_s` and
  `spotify.playlist_changes_by_others`. A config file that has them still loads, and the log says to remove them;
- `jarvisctl pc-audio`, which now names `jarvis --pc-audio`.

**What stays.** `Origin.PC_AUDIO` and its refusals stay in the gate. A job that a caller scheduled through an earlier release runs
as theirs, and session transcripts and recordings from then are read as someone else's words. So what ADR 0003 and 0031
say about whose words count holds. What they say about listening and the grant is history, as is all of ADR 0015.

**A caller's voice from the speakers.** While the mode runs on this PC, the voice service records the default output during a
request at the microphone and compares the two. A request that the PC played is dropped with the low note. While the mode does
not run, nothing is recorded or compared, and [ADR 0056](0056-no-refusal-without-an-echo-check.md) holds as before. Jarvis's own voice is
silence in that recording, so the owner can talk over it. A bare wake word is still greeted, since there is no request to compare.
A friend's microphone that sends the owner's own voice back into the call could make a request look like an echo.
