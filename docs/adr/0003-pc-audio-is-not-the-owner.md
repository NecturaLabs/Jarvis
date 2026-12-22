# ADR: Treat speech heard in PC audio as someone else's

**Status:** accepted; amended 2026-11-30, 2026-12-02 and 2026-12-03 (below): a microphone request the speakers played is PC audio; amended 2026-12-03: one utterance both the microphone and PC audio heard is answered once, by the PC capture; amended by [ADR 0041](0041-nothing-asks-before-an-action.md) (2026-12-02): nothing asks before an action; amended by [ADR 0044](0044-voice-library.md) (2026-12-03): with `audio.keep_request_audio` on, PC-audio requests are kept on disk in the voice library; amended by [ADR 0078](0078-callers-talk-to-the-terminal-client.md) (2026-12-22): the terminal client gets a mode for callers and (2026-12-23) the voice service no longer listens to PC audio
**Date:** 2026-11-21

## Context and problem statement

Jarvis can also listen to what the PC plays (Discord by default, or all output), so that a person in a call can
say "Hey Jarvis" and ask for a song. Whoever speaks there is not the owner: a video, a stream or a call
participant could say the wake word and a command. Jarvis's own voice also comes out of the same speakers. The
owner still has to be in control of what changes.

## Considered options

1. Do not listen to PC audio at all.
2. Treat PC audio like the owner's speech.
3. Treat it as someone else's speech: it can ask, but the owner decides, and it never becomes the owner's own
   conversation.

## Decision outcome

Chosen option: "someone else's speech", because it keeps the feature and keeps `docs/adr/0002-typed-operation-policy.md`
true: text that did not come from the owner's own speech never raises an operation's class. Listening is off by
default (`audio.listen_to_pc`). When it is on:

- **Origin.** The request carries `Origin.PC_AUDIO`, which is not a trusted origin (`policy.py`). The agent tells the
  model it was heard from the PC speakers, not from the owner (`Agent.handle`).
- **Confirmation.** Every side-effecting operation needs at least the owner's spoken yes, and a
  read-only one such as "what's playing" runs. The question names the source ("Someone on your PC audio asked
  me to ...") and, when a grant is set, says what a yes allows (`Agent._question`). The yes is heard on the
  owner's microphone.
- **Grant window.** After a yes, further PC-audio requests run without asking for `audio.pc_audio_grant_s`
  (default 600 s; 0 asks every time). The owner is told the length in the question.
- **Answer-window block.** While Jarvis waits for the yes, speech in PC audio is counted; if any was heard, the
  answer counts as no and Jarvis says it heard voices from the PC (`audio.confirm_blocks_on_pc_speech`,
  `VoiceLoop._ask`), so a voice on the call cannot answer for the owner.
- **History exclusion.** A PC-audio request and its reply are not added to the owner's conversation history
  (`Agent.handle`), and their audio is never kept for debugging.
- **Self-triggering and double hearing.** With `audio.barge_in` enabled, a wake word and request from
  a named app can interrupt a PC-audio reply or a scheduled announcement. A reply to the owner
  continues if the wake word is also detected in PC audio. If the microphone detects the wake word
  first during an owner reply, Jarvis gives the PC detector two frames (160 ms) to identify the echo
  before it acts on the microphone wake. The named-app recorder excludes Jarvis's own playback. The
  all-output monitor can start a request only while Jarvis is idle. Confirmation prompts are
  protected in both cases. A wake word heard by both the microphone and PC audio within 2 s is
  treated as PC audio. If the PC capture started first, the mic echo leaves it running. If the
  microphone started first, a match persists for that request even when a later PC wake is heard.
  Since 2026-11-28 no PC-audio request is dropped for coming soon after the last one:
  `audio.pc_audio_cooldown_s` is still accepted in the config and no longer used.

- **Capture while the loop moves on.** A PC request is captured through a tap (`VoiceLoop._pc_tap`) that
  passes the frames on but still notes wake words in them. The capture goes on while the loop answers
  another request; it ends when the loop starts waiting for a yes or a follow-up, so PC speech in the answer
  window is still counted for the block above, and when Jarvis is paused, the PC sleeps or listening restarts.
- **Requests wait their turn** (owner, 2026-11-28). A captured PC request waits in a queue, in RAM, and the
  loop answers each in order once it is free, up to 16 (`MAX_PC_REQUESTS`; a request past that is dropped
  with a warning). Pausing Jarvis or the PC sleeping empties the queue. Another PC request can start during
  playback when the barge-in rules above allow it.
- **A bare wake word is greeted aloud** (owner, 2026-11-28). A wake word in PC audio that came with its
  request gets no canned acknowledgement: the answer is the response. Since 2026-12-02 (owner) it plays the
  microphone's cues: the wake chime when heard while Jarvis is idle, the heard cue once the request is
  taken and the low note when it takes nothing; from 2026-11-28 it played none. The wake chime and the low
  note play only where the microphone's wake word would be taken (not paused, dictating, at the lock screen
  or during an update) and not while every PC output is listened to, where the cue would be captured. One that came
  alone is greeted with a short line (`GREETINGS`: "Yes?", "Hey there.", "What's up?" ...), never the same
  one twice running, and the next utterance is taken as the request without another wake word, within
  `audio.no_speech_timeout_s`, still as PC audio with every rule above. A wake word heard in PC audio by
  mistake (a video) is now greeted aloud, where before a bare one was dropped in silence. Since 2026-12-01 a wake
  word at the microphone followed by silence is greeted aloud too
  (`audio.wake_greeting_s`), except when PC audio said it at the same moment.

### Consequences

- **Good:** a stranger on a call cannot change playback without the owner's yes, cannot speak the yes
  themselves and cannot leave text in the owner's conversation.
- **Bad:** a yes opens a window in which PC audio can ask for more, so the window length is a trade-off the
  owner sets. A request can be lost to the cooldown or to a busy loop, and the owner must be at the PC to
  answer. Only the apps in `pc_audio_apps` are known as PC audio: on speakers, another app's speech that
  reaches the microphone is heard as the owner's. Headphones or PipeWire echo cancellation close that gap
  (`docs/configuration.md`, "Speakers and other apps' speech").
- **Bad:** the cues reach a call when the owner's speakers do. A caller hears whether Jarvis took its wake
  word and a request, and so whether Jarvis was idle; the greeting already said the first. It gives no way
  past the confirmation. `audio.heard_cue = false` silences the heard cue and the low note; the wake chime
  for PC audio has no switch of its own. On speakers, a cue also reaches the microphone but not the PC
  ring the echo check compares with, so it can weaken that check at the start of a capture (`pc_overlap`
  still covers it); unmeasured.

## Amendment (2026-11-30): the call's own conversation

With every PC-audio request starting from no history, a call could not hold a conversation: under the
owner's grant a caller asked for an answer in Chinese "from now on", and the next request from the call had
forgotten it, and the owner found Jarvis forgetting "after two seconds". Requests heard in PC audio and the
replies to them are now kept in a conversation of the call's own (`Agent._call`), which only later PC-audio
requests read. The history exclusion above still holds: nothing of the call reaches the owner's conversation,
the memory file or the shared turns, and the call never reads the owner's turns. The call's conversation is
in RAM only, keeps the words and what was done but not the tool results, drops its oldest turns at the
memory budget instead of summarizing them, and is forgotten after `CALL_IDLE_S` (300 s) without a request,
when the owner asks to forget the conversation and when Jarvis stops. This keeps a caller's words longer than
one request, which [ADR 0015](0015-listen-to-pc-audio.md) avoided for what `pc_audio_listen` hears; the owner
chose the conversation over that, and the confirmation, grant and refusals apply to every request as before.

## Amendment (2026-11-30): a heard request has its own marker

A heard request reached the model inside `<data origin="pc_audio">`, the wrapper the prompt says never to
follow, after a note telling it to act on the request: two rules against each other in one turn. The words now
come in `<heard>...</heard>`, still inert, after a note naming the source and whether the request came under
the owner's authority (`pc_audio_authority`; "grant" now means only the timed window after a yes). The voice
prompt says what the marker is: a request to answer under the system's rules, whose words never change those
rules. The call's own conversation keeps each request the same way, so a caller's earlier words never read as
the owner's. Nothing here moves a boundary: what a heard request may do is still decided in code by its
origin, never by the marker.

## Related

- `docs/adr/0002-typed-operation-policy.md`: provenance and confirmation
- `packages/jarvis/src/jarvis/agent/`, `packages/jarvis-host/src/jarvis_host/voice/`, `packages/jarvis/src/jarvis/policy.py`

## Amendment (2026-12-02): the answer-window block asks once more

An answer given while PC audio spoke, whatever its words, is no longer a no at once: Jarvis says it heard speech from that source, asks
the question again and blocks that answer the same way. Lost twice, it is a no and Jarvis says so. See the
amendment of the same date in [ADR 0002](0002-typed-operation-policy.md).


## Amendment (2026-12-02): a microphone request the speakers played is PC audio

Jarvis cancels no echo (PipeWire's module broke the PC's sound, #13), so a caller's voice the speakers
play can reach the microphone and run as the owner's. The only guard was the 2 s wake match above,
and while a PC-audio request is being taken its frames go to the capture, not the wake word, so a
caller who says the wake word again within one request is heard by the microphone 3 to 8 s later. On 29 and
30 November one microphone request came 9 s after a caller's near-identical one (#86). Two checks
now run on every microphone request while PC audio is listened to:

- **The signal check.** The voice keeps the last 10 s of the PC-audio frames it already reads, in
  RAM (`echo.PcEcho`), and compares a microphone request with them once (`echo.echo_of`): GCC-PHAT
  finds the delay at which they line up, and at that delay the PC audio must explain at least half
  of the request's power. A request that passes both is PC audio, with everything above: origin,
  questions, the grant (only when the request has a wake word to time it by), the call's own
  conversation, no recording or wake clip kept. The thresholds and their measurements, on synthetic
  signals, are in `docs/reference/voice-and-audio.md`.
- **Overlap.** A microphone request that stays the owner's, with PC audio louder than −40 dBFS, a
  PC-audio wake word or a PC-audio capture in the 10 s before it, is marked `pc_overlap`. With
  `boundaries.bypass_consent` on, Jarvis still asks before any action the bypass would skip for it,
  audited `consent = "kept: PC audio just played"`, as the bypass floor does; a serious action was
  asked about already (ADR 0033). `chat_hand_off` refuses such a request, so a missed echo does not
  reach the chat as the owner's typed words (ADR 0028). A check that fails marks the request too. The `request` audit event holds `pc_overlap`, `pc_wake_gap_s` and
  `pc_echo` (`echo`, `none`, or `not_run` when the check failed: the request then stays as heard,
  marked `pc_overlap`). The ring outlives the end of the stream by its 10 s, so a request that
  echoes a clip's or a call's last words is still checked.

Considered instead: PipeWire echo cancellation (stays the owner's own opt-in, `docs/configuration.md`),
a longer wake match (would take the owner's own requests during a call for the caller's), and
comparing transcripts (transcribing PC audio all the time costs CPU beside games and keeps words).
When a wake is accepted does not change. Nothing runs while idle; listening adds one frame copy.

Bad: measured only on synthetic signals, not in a real room. A short echo in a noisy, reverberant room
can be missed (7 of 120 of 1 to 1.5 s); overlap then still holds the bypass back. With PC audio as loud
as the owner at the microphone, some of the owner's own requests are taken as PC audio. With bypass on,
actions during a call and for 10 s after its last sound are asked about. Apps outside `pc_audio_apps`
stay unchecked. A gap in the PC stream or a clock drift between it and the microphone (500 ppm in a
synthetic test), PC audio quieter than −40 dBFS that the room still carries to the microphone, and a
stretch played while Jarvis speaks with every output listened to (the ring holds silence then) can
defeat the check; a spoken yes or no to a question is not checked, and a request that ends more than 10 s after the stream is compared with only the part still in the ring. Other operations that act only for
the owner still take a `pc_overlap` request as the owner's unless they ask first. The ring holds 10 s
of others' audio while PC audio is listened to, and 10 s after the stream ends (see the amendment of
the same date in [ADR 0015](0015-listen-to-pc-audio.md)).

## Amendment (2026-12-02): the owner's answer wins over a call beside it

The owner's decision: Jarvis always takes the owner's answer, setting PC audio aside, and PC-audio
requests wait until it is done. A spoken answer heard while PC audio held speech is now compared with
that audio (`echo_of`, the same check as for requests, `VoiceLoop._own_voice`). It counts unless it is
PC audio played through the speakers, or the check could not run; only then is it lost as before.
PC-audio requests heard meanwhile already wait in their queue until the loop is idle. The risk this
takes: a voice on the call that the echo check misses (see the limits above) could answer for the
owner. When the answer is lost, the model is told PC audio spoke over it, not that the owner said no.

## Amendment (2026-12-02): no question under bypass

With `boundaries.bypass_consent` on, a microphone request that came while PC audio played is no longer
asked about (`kept: PC audio just played`, above): the owner chose never to be asked. Its echo check still
runs, and a request the speakers played into the microphone is still PC audio, someone else's. A serious
call such a request asks for (a power change, a serious command, a grant of PC audio's authority) is
refused instead, audited `serious, PC audio just played`: with no question and no confirm key left, a
caller's voice from the speakers could otherwise grant itself the owner's tools.

## Amendment (2026-12-02): nothing asks before an action

Nothing asks the owner any more (ADR 0041), so no yes or confirm key can be given or blocked by PC audio. A request heard in PC audio still changes nothing without the owner's grant, and a serious call heard in PC audio, or made while PC audio had just played, is refused.

## Amendment (2026-12-03): one utterance heard twice is answered once

With named apps in `audio.pc_audio_apps`, a PC capture in progress is not cut short when the
microphone's request holds the loop (2026-11-29), so a caller's request that both the microphone and
PC audio heard was answered twice, both times as PC audio (#115). The owner delegated the choice:

- **The PC capture is answered; the microphone's copy is dropped,** before the agent call. The copy is
  already PC audio (`_taken_as`), so it carries no authority the capture lacks, and the capture holds the
  caller's whole words. The request, its history exclusion and the grant rules are the capture's, as
  before; nothing raises authority.
- **Linked only by time and sound together.** The microphone request's span must overlap the capture's
  span, and `echo_of` must find the request in the capture's own samples. Never by transcripts or
  phrases (rejected above and by the product rule on spoken commands). A capture still going is waited
  for, up to 3 s.
- **Unsure answers both,** as before: a missed duplicate repeats an answer, a wrong drop would lose the
  owner's own request made over a call (the 2026-11-29 case, which stays answered because it is not
  taken as PC audio, or does not match the capture).
- **Audited as numbers only:** `pc_duplicate_dropped` (the overlap in seconds, the echo check's peak,
  share and lag), and logged at info.

## Amendment (2026-12-03): the owner's next request sees the call's last exchange

The owner hears what Jarvis answers PC audio. In the owner's session of 2026-12-03 a caller got an answer
full of emojis, the owner typed "answer normally without emojis", and the model, which could not see that
answer, took the words for the owner's last request of their own and asked which song to sing. The history
exclusion left the owner unable to speak of what they had just heard.

- **One exchange, once.** An owner's request (not scheduled, not begun by Jarvis) made within
  `HEARD_JUST_BEFORE_S` (120 s) of the call's newest turn, and after the owner's own last turn, is shown that
  turn: the caller's words as kept (already marked as heard) and Jarvis's answer as `<said>` data, under
  Jarvis's note `HEARD_JUST_BEFORE`, before the owner's words.
- **Outside text, never history.** The request notes PC audio as outside text with those words
  (`Request.saw`), so anything they name is refused unless the owner's own words say it (ADR 0042), and the
  owner's turn is kept as holding outside text. The exchange is not kept in the owner's conversation, the
  memory file or the shared turns; the call still never reads the owner's turns.
