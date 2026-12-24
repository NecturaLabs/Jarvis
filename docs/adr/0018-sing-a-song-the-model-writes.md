# ADR: Sing a song the model writes as notes, with a speaking-voice singer and an optional GPU one

**Status:** accepted 2026-12-03 as built: `sing` is a safe call and the owner switches it off in `[boundaries.classes]`; amended 2026-12-03 (below): the chat sings through the voice service; amended 2026-12-08 (below): SoulX-Singer is the singer; noted 2026-12-24 (below): no front end sends a song
**Date:** 2026-11-26

## Context and problem statement

The owner wants Jarvis to sing when asked, in any words ([ADR 0013](0013-free-speech-no-new-shortcuts.md): the
model decides what a request means, and Jarvis ships no stored tune, phrase or trigger). A song is sound Jarvis
makes, not words it says, so it has to play where speech plays: after the words before it, over the same
`pw-play` stream, ended by the wake word or `jarvis hush`, and silent while Jarvis is paused
([ADR 0008](0008-speak-while-writing-and-barge-in.md)).

Jarvis is local and free ([ADR 0005](0005-local-only.md)), runs beside games, and must use no GPU or CPU while
idle. The best singing-voice models need the GPU and a large download, which not every install has, so singing
has to work without them.

## Considered options

1. A single singer: the GPU model only.
2. A single singer: the speaking voice moved to each note on the CPU only.
3. Both, with the GPU model optional and the speaking voice as the fallback.

## Decision outcome

Chosen option: 3. The CPU singer ships ready and always works. The GPU singer sounds more like singing, but it
is 1.3 GB, needs Vulkan, and can fail, so it is an extra the owner installs and a failure falls back to the
CPU singer instead of leaving the owner without a song.

- **The tool contract.** One operation, `sing` (`packages/jarvis-host/src/jarvis_host/sing/ops.py`), with a list of notes `notes` and an
  integer `tempo_bpm` (40 to 220). Each note is an object with a `syllable`, a `pitch` and `beats`, so the
  schema itself says what a note is and the argument check refuses a wrong shape before the score is read
  (`hap-`, `py`, `~`: a trailing `-` joins syllables into one word, `~` holds the sound before it on to a new
  pitch; the pitch `rest` is a rest and a note without a syllable is sung on "la"). The score started as one
  string of `TEXT PITCH BEATS` notes; the audit log then showed most of `sing`'s failed calls were that free text
  written wrongly, so it became a list. The score is checked in code before any sound is made
  (`packages/jarvis-host/src/jarvis_host/sing/score.py`): at most 64 notes and 30 seconds, pitches C2 to C6, 0.125 to 8 beats a note,
  letters only. Every refusal says what to change, so the model can try again.
  The list costs the reply cap more than the text did (about 46 characters a note against 12), so by voice at
  the default `agent.reply_tokens` of 400 a song of more than about 19 notes is cut off; a cut `sing` call is
  told to be shorter, within three quarters of an answer, and the chat does not sing. A positional note
  (`[syllable, pitch, beats]`) would cost a third as much but trades named keys for order, which is what the
  audit log's failures came from, so it was not taken; `agent.reply_tokens` raises the limit.
  The model writes the song; the tool description names no song.
- **The policy class.** `sing` is class `safe` with `side_effect=True`. It changes nothing on the PC, like
  speaking, so it needs no yes of its own. It is still an action: outside text in the request (a web page) raises
  it to `confirm` ([ADR 0002](0002-typed-operation-policy.md)), it takes a slot in `max_actions`, and a reply
  that claims it sang is not challenged as a claim with no action behind it. `side_effect=False` would have
  skipped all three, and a page could then make Jarvis sing with no yes.
- **Asking first follows the owner's setting.** A song raised to `confirm` is asked about like any action, so
  with `boundaries.bypass_consent` on (its default, the owner's choice) it runs without a question, as every
  `confirm` action does; with it off, Jarvis asks. Singing has no exception of its own either way. The
  question carries the song's length and all its words ("Should I sing a 12-second song with these words:
  …?"), never only how it starts, since the yes is bound to that exact score's action hash: two songs that
  begin alike are asked about differently. The score is checked before anyone is asked (the operation's
  `prepare`), so a score that cannot be sung is refused with its reason and never asked about.
- **Where it plays.** The result carries a `Sound`; the voice's `Hooks.play` queues it in the speaker
  (`Speaker.queue_sound`), so it plays like a reply. A channel with no way to play it (the chat, `jarvis ask`,
  `speech-test`) is not offered the tool, and a call that still reaches one fails with a message the model is
  told. The speaker checks a song for its own wake word in chunks of 2.5 seconds, each against its own sound
  and only the words sung in it (the score gives each word's seconds), so only a stretch that sounds like it
  cannot be spoken over: a song that names the assistant once is guarded around that word alone, with an
  Azure keyword model too, which wakes on the name without "Hey". A song plays as it was made, its rests
  included; only a sentence's padding is trimmed. The model may end a request with no words after a song,
  `stay_quiet` included: that ends it in silence without the hush that drops what is queued, so the song plays
  in full. Only the wake word, `jarvis hush` and a pause stop a song once it is queued.
- **The two engines.** `[sing] engine` is `auto`, `speech` or `soulx`.
  - `speech` (`packages/jarvis-host/src/jarvis_host/sing/psola.py`): Kokoro says the words, Praat's overlap-add stretches each vowel to its
    note and sets its pitch. It uses the Kokoro files Jarvis already has and the new `praat-parselmouth`
    dependency (GPL-3.0-or-later).
  - `soulx` (`packages/jarvis-host/src/jarvis_host/sing/soulx.py`): SoulX-Singer, run by audio.cpp's `audiocpp_cli` on the GPU through
    Vulkan, one process per song that exits afterwards, so nothing holds the GPU while Jarvis is idle. The
    reference clip is the same song sung first by the CPU singer, so no recording ships and the song comes out in
    Jarvis's own voice.
  - `auto` is `soulx` when its files are installed, else `speech`. It does not look at how busy the GPU is or
    how much VRAM is free, and SoulX-Singer's peak VRAM and its effect on a game's frame time while it runs are
    not measured: until they are, this ADR stays proposed and `auto` beside a game is unproven. The CPU song is made first in every case, so
    when SoulX-Singer exits with an error, writes a file Jarvis cannot read, a file cut short of its own header
    or a song more than 0.25 s off the score's length, or runs past 20 seconds, that song is sung instead and
    the log says why. The edges of silence Jarvis asks SoulX-Singer for are taken off, so both singers' songs
    start on the score's first beat and keep its rests.
  - **Stopping a song being made.** Whatever would silence a song stops it while it is made: the wake word
    (the voice listens for it then, though nothing plays), `jarvis hush`, a pause, or Jarvis stopping. The CPU
    singer stops before its next phrase; SoulX-Singer is not started, or is killed with every process it
    started and its private folder removed. The call is reported as stopped (`tool_stopped` in the audit,
    "Stopped:" to the model), never as a song. The request's time left bounds it as well: the CPU singer stops
    when it runs out, and SoulX-Singer is given no more than it and is not started with under 5 s left, when
    the CPU song is sung.
- **SoulX-Singer is optional and never downloaded at run time.** `uv run tools/get_singer.py` is the only way
  the files arrive, run by the owner. It fetches each file from its pinned upstream release, checks its size and
  sha256 before keeping it, and takes only the runner, its libraries and licences out of the archive. The pins
  are in `packages/jarvis-host/src/jarvis_host/models.py`: the archive, the model, and every one of the 23 files of the runner bundle by
  size and sha256 (`SOULX_RUNNER`). The installer writes the bundle to a new folder, checks it whole, and only
  then puts it in the old one's place, so a half-written or partial bundle is never in place. Before every
  song Jarvis checks the bundle again (each file a regular file, not a link, with its pinned size and sha256,
  hashed again only once it changed, and the runner executable) and the model's size; when that fails, the CPU
  song is sung and the log says why. `jarvis doctor` runs the same check. Jarvis starts the runner as a
  separate program and ships none of its files.
- **The off switch is `sing = "deny"`** under `[boundaries.classes]` (also `jarvis tools sing off`). That is
  this repository's convention for any tool ([ADR 0002](0002-typed-operation-policy.md)), so there is no separate
  `[sing] enabled` key. A denied `sing` is not offered, and `jarvis doctor` checks nothing of the singer.
- **A pin younger than the usual wait.** The runner pin is audio.cpp v0.9.6, released 2026-11-14 and 12 days old
  when pinned, under the two weeks this project usually waits for a release. It was the version measured. It stays pinned until the owner decides otherwise: wait for 2026-11-28 and
  re-pin the same release, or test v0.9.5. The archive and runner hashes are in `docs/models.md`.

### Consequences

- **Good:** Jarvis sings any song the model writes, in its own voice, with nothing stored or hardcoded, by voice
  only, and with no cost while idle. Without the 1.3 GB download it still sings.
- **Bad:** the CPU singer sounds buzzy and synthetic, since vowels are stretched up to 20 times. Nobody listened
  to either singer when this was written: pitch and length were measured, how they sound was not. SoulX-Singer's
  VRAM use and its effect on a game's frame time are not measured. Its weights are Apache-2.0, but the sources
  of its training songs are not named. Each song takes a slot in `max_actions`, and a song asked for after web
  text waits for a yes only while Jarvis asks first (`bypass_consent` off); the question then reads out every
  word of the song, up to 64.

## Related

- [ADR 0002](0002-typed-operation-policy.md): classes, provenance and the off switch
- [ADR 0005](0005-local-only.md): local and free
- [ADR 0008](0008-speak-while-writing-and-barge-in.md): speech playback and barge-in
- [ADR 0013](0013-free-speech-no-new-shortcuts.md): no hardcoded phrasings
- `packages/jarvis-host/src/jarvis_host/sing/`, `packages/jarvis-host/src/jarvis_host/audio/` (`Speaker.queue_sound`, `run_singer`), `tools/get_singer.py`,
  `docs/models.md` (Singing), `docs/configuration.md` (`[sing]`)

## Amendment (2026-12-01): a long song goes in verses

Songs by voice kept running past the cap: a cut `sing` call told to be shorter was cut again, and the owner
heard that the answer was too long. The default `agent.reply_tokens` is now 1024, room for about 60 notes,
and a song longer than one answer is sung in parts: the tool's description says one verse to a call, and a
cut `sing` call is told to send it that way (`Operation.in_parts`), each verse at most half an answer. The
verses play in order, each after the one before.

## Amendment (2026-12-02): a cut `sing` call sings what arrived

In 10 of the owner's 14 song requests on one evening the model still wrote the whole song into its first
`sing` call. The call was cut at the length of one answer, thrown away and written again in verses, which
cost about 20 s before a note was sung. A cut `sing` call is now read as far as it came
(`Operation.cut_args`, `sing.ops.cut_args`): the notes that arrived whole, up to the last one that ends a
word and at least four, are sung as a call of their own, and its result tells the model that the call was
cut and to send the rest from there in verses. The part is the model's own text, ended after a note and
closed, so nothing in it is rebuilt: the tempo is kept when it came before the notes, and only a repeat
count is left out. The message is handled like a whole one with that part as its last call: the schema,
the policy, the question to the owner, the score's own rules and the audit log apply as written
(`call_cut` records `kept`), and a part that was refused or failed is not called sung. A model that sends
too much again is cut and sung again from there, within the request's own limits on steps, time and
actions. Only an operation that sets `cut_args` gets this: every other cut call still never runs.

## Amendment (2026-12-02): the vowel on the beat, and a song a little off is sung

An audit of singing read the audit log's counts and the singing-synthesis literature.

**What was refused.** Of 91 `sing` calls in six days, 51 sang nothing. Most of those were the old text
format and cut calls, both fixed earlier. The rest were scores a singer would have sung anyway, each refused
and written again at the cost of a model turn:

- A song a little over 30 seconds (30.6 to 32.4 s, four times in a row in one request). It is now sung up
  to its last whole word that fits (`score.fitting`, at least four notes), the question to the owner names
  only the words sung, and the result tells the model how many notes were left out and to sing them in its
  next call. A song with fewer than four notes fitting is still refused.
- `~` after a rest or as the first note (five times). Nothing sounds there to hold, so it is sung as a note
  without a word, on "la", and the holds after it hold that.
- A pitch outside C2 to C6. The CPU singer moves a song by octaves to its voice anyway, so the octave a
  song is written in says little: the schema takes any octave from 0 to 8, in either case, and a song
  outside the range is moved into it by the fewest whole octaves that fit the most of its notes, with any
  note still outside folded in alone.
- `notes` sent as the JSON text of a list (three times). `validate_args` now reads such text as the list
  and checks it like any other, for every tool with a list argument.

**What sounded late.** The CPU singer started each syllable's first consonants on the beat, so the vowel,
which is what a listener hears as the note's start, came late by the length of those consonants. Singing
synthesis agrees on the opposite: the vowel onset sits on the beat and the consonants before it take their
time from the end of the note before (the KTH singing rules, Sinsy's time-lag model, Vocaloid and
Synthesizer V). `psola._regions` now does that within a phrase, taking at most half of the note before; the
first syllable of a phrase still starts on its beat, as nothing sounds before it. The glide to the next pitch
moved the same way: it was centred on the note boundary, and is now in the last 40 ms of the note, so the
voice is on the new pitch when the vowel starts.

**Looked at and left.** The vibrato (5.5 Hz, half a semitone peak to peak, after 0.3 s) is inside the
measured range of sung vibrato (5 to 7 Hz, about a semitone or less). A song is as loud as speech: it is
made from the speaking voice at its own level and only turned down when it would clip. Whether a vocoder
such as WORLD holds a long vowel better than overlap-add was not settled by what was read, so the singer
keeps Praat's. Lyrics in a script other than Latin are still refused, as before.

**A whole song in one request.** A request has 8 model calls, 12 tool calls and 90 seconds, and one answer
holds about 60 notes, so a song stopped after four or five verses at best; most requests sang one verse of
8 to 16 seconds and ended, because the result told the model to say a few words and stop. Now each sound
played earns its request one more step, one more call and the time its step took (at most 60 s), up to 16
parts (`agent.MAX_SOUND_PARTS`), about a five-minute song; a request that plays no sound has the limits it
had. A verse plays as soon as it is made, while the next is written. The result of each verse tells the
model to sing the next one until the song's end, unless the owner asked for a part, and the tool's
description asks for the song's letter notes with its lyrics, so the words are the song's own too.

None of this was listened to: the tests measure where the vowel and the pitch land in the rendered sound.

## Amendment (2026-12-02): the words as one text, laid on the notes in code

Tried against the model after the audit, two songs showed the same fault: the model cannot split words into
syllables and line them up with notes. A made-up song had "fall" and "ing" as two words, each said alone;
a looked-up one put a whole word on one note and left the notes after it without a word, sung on "la", so
half the lyrics were lost. `sing` now takes `lyrics`, the words of the part as one text, beside the melody:
`score.spelled` lays them on the notes, a syllable a note, splitting a word at the hyphens the model wrote
or else by its vowels, with rests and holds keeping their place. Notes past the last word hold it; words
past the last note are not sung and the result names where the notes ran out, so the next call goes on from
there. The call is then its notes with their words, which is what the owner is asked about and what a yes is
bound to. `lyrics` comes before `notes` in the schema, so a call cut at the length of one answer keeps its
words. A note may still carry its own syllable when no lyrics are given.

## Amendment (2026-12-02): a real song is looked up before it is sung

Asked by voice for a known song, the model searched for nothing and sang eight seconds of a tune of its
own. The description alone did not hold it to a look-up. `sing` now has a required `song`: the real song's
title and artist, or an empty text for a song the model makes up. A call that names a song in a request
into which no web text has come (`Request.outside`) is refused once (`OperationNudgeError`), with the steps
to take: search for the song's letter notes with lyrics, read a result, sing those. The same call made
again after that runs, so a song nobody has published notes for is still sung, as the model's own tune.
A song already looked up earlier in the conversation counts while its web text is still held.

## Amendment (2026-12-03): the chat sings through the voice service

The decision above says a channel with no way to play a sound is not offered `sing`, and the chat had none. #109
asked for singing in the chat window. The maintainer delegated the decision on 2026-12-03 and it is the
recommended build below.

**Options.** (1) The chat plays the song itself: two processes would then play audio, and the wake word and
`jarvis hush` would not stop a song the chat started, which breaks the rule above that only they and a
pause stop a song. (2) The chat renders the song and the voice service plays it. (3) Leave the chat without
singing. Option 2 was taken.

**What changes.**

- `sing` is offered in the chat only while the voice service answers its control socket (`Operation.offered`,
  asked at most every 3 s, so the tool list changes only when the service starts or stops). With none running,
  the chat does not offer it and its prompt says singing needs the voice service, so the model neither calls it
  nor writes the lyrics out in its place. `jarvis ask` and the coding apps are still never offered it.
- The chat renders the song as it did the voice's, and its `play` hook (`Hooks.play`) hands the sound to the
  service. A new control command, `play_song` (`packages/jarvis-host/src/jarvis_host/control.py`), names one file: a WAV the chat just
  wrote into `songs/` in Jarvis's state folder (the folder 0700, the file 0600 and the owner's). It is accepted
  only from the owner's own user, as every control command is (`SO_PEERCRED`).
- The service trusts nothing in the request (`take` in the module `sing/handover`). The path must be that
  folder and a name of the form the chat writes, with no `..`, no sub-folder and no link (it is resolved, and the
  file is opened without following one); the file a regular one of this user, mode 0600, with no second link, at
  most 8 MB; a 16-bit mono PCM WAV of 8 to 48 kHz holding one song (at most 35 s a pass, all passes within five
  minutes); and the words the speaker's check for its own wake word reads, carried in a chunk after the audio,
  in the form the chat writes. It reads the file and removes it at once, whether it then plays the song or
  refuses it, so no file is left after a song and a refused one is never read twice. A path outside the folder
  is refused and the file it names is left alone; each word is at most 64 characters, all printable (no
  control, format, surrogate, unassigned, private-use or line, paragraph or other separator character, so no
  no-break or ideographic space; an ordinary space passes) and within the song's own length, a quarter
  second over taken for a singer's rounding. A file left behind (a chat that died mid-handover) is swept
  when the service starts. At most four songs wait, each for at most a
  minute; a song dropped for waiting too long is audited as `song_dropped`, numbers only.
- The voice loop plays it like a reply, through its own play path (`VoiceSpeech._play`), between requests,
  with no chime and no follow-up window after it. The wake word held while it plays, `jarvis hush` and a pause
  stop it as they stop a spoken song, and a request heard over it is answered next. A song waits while the owner
  dictates or a meeting runs, as a reminder does.
- A request in the chat that is still writing the next verse must stop when the owner stopped the song. The
  service counts the stops (`jarvis hush`, a pause, speech over Jarvis) and answers each song with the count; the
  chat sends the count with the request's next verse, and a verse sent after a stop is refused, which the model is
  told as a stopped song. A new request reads the count when it begins (the service's `status` answers it as
  `song_stops`), so a hush while its first verse is rendered is not missed. A song waits for the voice loop from
  when the loop could first play it, not from when it arrived, so the later verses of a long song are not
  discarded behind the first; one that still waited over a minute (the owner dictating) is dropped, counts as
  a stop and the request is told. Esc in the chat does not stop a song already handed over: the owner's way to
  stop it is the wake word, `jarvis hush` or a pause.
- The song's words show in the chat while it plays, as a `Singing: …` line, and not again in the reply: the
  model is told never to repeat the lyrics, as in the voice.
- The decision above on the policy class, the off switch (`sing = "deny"`), the score's limits and the verses
  stands unchanged.

**Consequences.** Good: one process plays all the audio, so every way to stop a song works on a song from the
chat, and nothing about the singers changes. Bad: the chat process loads the Kokoro voice (and runs SoulX-Singer
when installed) to make the song, as the voice service does for a spoken one; the control socket now reads a
file the chat names, which the checks above confine to one folder of the owner's own; a chat has no singing without the voice
service, by choice; the chat's request carries about 1.9 K characters (1,934) more of tools, and its cached
prompt start is rebuilt once when the voice service starts or stops. Not measured: how long a song takes to start from the chat on the owner's PC, and the router
benchmark with `sing` in the chat's tool list (the benchmark's `sing` cases now run in both channels).

## Amendment (2026-12-08): SoulX-Singer is the singer

The owner chose SoulX-Singer as Jarvis's singer (#105). It is installed with `uv run tools/get_singer.py`, and
`[sing] engine = auto` picks it once its files are in the data folder; the speaking-voice singer stays the
fallback when they are not. Not chosen: keeping the speaking-voice singer, whose stretched vowels sound
synthetic on long notes, and a WORLD vocoder for long vowels, not shown to sound better. SoulX's VRAM use
beside Strata on the current model is still to be measured (#105).

## Note (2026-12-24): only the voice sings

The chat window that rendered songs is gone: the terminal client and Jarvis Web are programs of their own
([ADR 0062](0062-cli-split-inline-tui-and-server-side-wake.md)), and neither offers `sing`. Nothing sent a song to
the voice service any more, so both halves of the hand-over that the amendment of 2026-12-03 describes were removed:
the `play_song` command, the `songs/` folder and the queue. The voice sings as before.
