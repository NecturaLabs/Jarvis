# ADR: Speak a reply while the model writes it, and let the owner speak over Jarvis

**Status:** accepted; amended 2026-12-03 (below): no confirmation hand-off, a wake held while Jarvis works; words said over Jarvis steer the request; the first sound sooner; amended by [ADR 0056](0056-no-refusal-without-an-echo-check.md) (2026-12-10): no `unchecked_audio` mark; amended by [ADR 0078](0078-callers-talk-to-the-terminal-client.md) (2026-12-23): the voice service no longer listens to PC audio
**Date:** 2026-11-21

## Context and problem statement

The owner found that Jarvis takes long to start speaking, and asked for the spoken reply to be streamed and for
the wake word to stop Jarvis mid-sentence so the request can be steered. Until now Jarvis waited for the whole
reply, synthesized all of it, then played it, with the wake word off while it spoke
([plan](../plan.md#speaking-and-barge-in), issue #12).

Measured on 2026-11-21 (Strata 0.1.62, Qwen3.6-35B-A3B, Kokoro `bm_fable`, not the default `bm_george`), for a
typical command:

| Stage | Time |
|---|---|
| End of speech (`audio.end_silence_s`) | 0.7 s |
| Transcription (`small.en`) | 0.4 to 0.7 s |
| First model call: reading the prompt (about 2,900 tokens: 941 of instructions, 1,970 of tool schemas) | about 4.5 s |
| First model call: writing a tool call | 0.3 to 1 s |
| The tool (Spotify) | 0.3 to 1 s |
| Second model call: reading only the new part, then writing the reply | 0.3 to 1 s |
| Synthesizing the whole reply | 0.3 to 0.4 s short, 1.4 s for four sentences |
| Silence at the start of Kokoro's audio | 0.23 s |

The largest cost is reading the prompt. Strata keeps its cache only for an exact continuation of the last
prompt and what it wrote: a new request that shares the system prompt and tools reused 0 tokens in every
probe, the `strata_prefix` mark Jarvis sends is ignored, there is no raw completions endpoint, and
`continue_final_message` is ignored, so Jarvis cannot prime the cache itself (`docs/models.md`). That
fix belongs to Strata. Within Jarvis, the time spent writing and synthesizing the reply can overlap with
speaking it.

Issue #12 set a constraint: only text that is final may be spoken, never words from a turn whose tool calls
have not resolved. In a stream, words are not known to be final until the message ends: the model can write
text and then call a tool, and Strata ignores `parallel_tool_calls: false`, so a `no_action` answer can be
followed by another call in the same message.

## Considered options

- Wait for each message to finish, then synthesize sentence by sentence (meets #12 to the letter; saves
  only synthesis time, so little for a short reply).
- Speak finished sentences as they are written, with the checks below (saves the writing time of all but the
  first sentence; a few words can come before a tool call in the same message).
- Make every step require a tool call, so each reply is a `no_action` argument (does not help: Strata still
  allows a second call after it).

For speaking over Jarvis:

- PipeWire's echo-cancel module, as the plan foresaw (a system change outside Jarvis, for the owner to make).
- The wake word stays on while Jarvis speaks, and each sentence is first run through a second copy of the
  wake model, so a sentence that would trigger it cannot be spoken over.

## Decision outcome

Accepted on 2026-11-21. The owner asked for the open decisions to be researched and settled; the research
is below.

Speak finished sentences as they are written, and listen for the wake word while speaking, after checking
that each of Jarvis's own sentences does not trigger it. The rules, all in code:

- Only the message's text, or the `reply` of a `no_action` call that comes first, is spoken; never a tool's
  arguments or reasoning. `no_action` is only streamed while the owner's settings let it run.
- A sentence that says something was done (`claims_action`) is held until the answer is whole once the
  answer so far says more deeds were done than the actions that succeeded in this request
  (`claimed_deeds`), or says anything was done after an action failed; the claim check then decides on
  the whole reply as before.
  While the first sentence is still being written, Jarvis can speak its first clause after checking it
  for an action claim. The rest streams at sentence boundaries. The full answer still gets the final
  claim check.
- Once a tool call follows spoken words, nothing more of that message is spoken and the audit log records
  `spoken_before_tool_call`. Sentences of the message's text already passed on play to their end, because
  they passed the claim check and hushing them cut a word in half; a sentence that says something was done
  (let through because an earlier action succeeded) is hushed at the call, as its own call may fail. A hush
  also ends the sentence playing then, so a preamble in the same message can still be cut, and a short claim
  that finished playing before the call began has been heard. Words of a `no_action` reply that turns
  out to be refused (its arguments are checked only once whole) or is not the only call are dropped unless
  already heard; an exact copy of the call, which the agent drops, changes nothing. This relaxes
  #12's constraint: words that passed the claim check may be heard before a call in the same message, or
  from a reply call that is then refused.
- When the claim check challenges the whole reply, the sentences already heard stay heard and the corrected
  answer follows them.
- A stream that ends without the server saying it is finished is a model failure, not a reply.
- At most 1,000 characters are spoken before the answer is whole.
- While Jarvis speaks, the wake word stops the speech and the request and starts a new one; a question
  spoken over counts as no, and no further line of that request is spoken. `audio.barge_in = false` turns
  this off.
- With PC audio on, a wake word heard there while Jarvis speaks is noted, so a barge-in that echoes it is
  treated as PC audio, as an idle wake heard on both already was ([ADR 0003](0003-pc-audio-is-not-the-owner.md)).
- Once a sentence about to play sounds like the wake word, the rest of that stretch of speech cannot be
  spoken over (sentences are checked as they are synthesized, ahead of playback). A check that fails counts
  as wake-like.

Issue #41 extended this to work before playback. The microphone watcher uses the normal wake score
while the model or a tool is working. The loop joins the watcher before reading either kind of
confirmation and starts it again when work resumes. A wake that cancels an in-flight model call is
audited as stopped even when the model returns its answer in one piece.

Issue #60 (2026-11-28) changed what the wake word does over Jarvis's speech. The speech is held rather
than dropped (`Speaker.hold`), the chime plays, and the watcher hears the request on its own thread.
Meanwhile the agent waits at its next step: its `cancelled` hook blocks until the capture is decided,
so no tool runs under what may be a request to stop. A request (0.15 s of speech, as after any wake word)
stops the speech and the request as before, and is answered from the audio already heard. With no
request within `RESUME_AFTER_S` (2 s, LiveKit Agents' `false_interruption_timeout`; the owner's
`no_speech_timeout_s` when shorter), or speech too short to keep, the speech goes on
(`Speaker.resume`): the sentence that was cut is said again from its start, and a song goes on from where
it stopped. A confirmation question spoken over still ends at once and counts as no. Dictation that
starts during the hold takes what was said, and Jarvis says nothing more of that request. Since
2026-12-01 a wake word while Jarvis works without speaking is held the same way (the owner: spoken to while
it works, it should stop to listen, then act): a request stops the work and is answered; without one the
work goes on, where it used to be cancelled at once.

When a request said over the reply stops it, Jarvis remembers only the reply's sentences that began to
play, with the note that the owner stopped it there, in its conversation and in the shared file, and
so does a call's own conversation for a reply to PC audio (2026-12-02: a caller's next words had answered
a question the cut left unheard). The
audit keeps the reply as written (`reply`) and what was heard of it (`reply_cut`). The agent keeps the
turn as soon as the reply is written and condenses the conversation while it plays (a summary is a
model call), then waits for playback to end (the `heard_reply` hook) before it cuts the turn and shares
it, so the next request and the chat read what the owner actually heard, never the words they cut off.
A sentence that was cut and said again after a resume counts once; a waiting line or a question is not
the reply's.

Measured: the check costs 6 to 33 ms per sentence. In direct playback, Jarvis's ordinary replies scored 0.001
to 0.035 on the wake model (the threshold is 0.5), and only lines like "Hey, Jarvis here" scored above 0.9.

### Consequences

- Good: a reply starts after its first sentence is written and synthesized instead of after all of it; a
  long research answer starts seconds sooner. Leading silence is cut to 30 ms, and the owner can interrupt.
- Good: one player plays a whole reply, so sentences follow each other without a new player each time.
- Bad: Kokoro now synthesizes while Strata writes; both use CPU threads. Measured: a two-sentence chunk took
  1.11 s instead of 0.63 s, and writing slowed from 45.7 to 41 tokens/s.
- Bad: a few honest words ("Let me look.") can be heard before a tool call that the same message makes.
- Bad: without echo cancellation, loud speakers next to the microphone may still let Jarvis's own voice reach
  the wake model at a level the direct check did not see. See
  [the optional interruption check](../playbook/owner-runs.md#interruption-and-follow-up).
- The first model call still reads the whole prompt; a Strata engine that honours `strata_prefix` removes
  about 4.5 s from every request.

## Research

Read on 2026-11-21:

- Pipecat and LiveKit Agents both speak text the model writes before a tool call, and on a barge-in keep
  only the words the user heard
  ([Pipecat](https://github.com/pipecat-ai/pipecat/blob/main/src/pipecat/processors/aggregators/llm_response_universal.py),
  [LiveKit turns](https://docs.livekit.io/agents/logic/turns/)). LiveKit users report as a defect a preamble cut
  off after its first word when the tool starts
  ([thread, 2026-05-18](https://community.livekit.io/t/we-need-to-talk-about-pre-tool-call-speech/1152));
  that is why the message's text now plays to its end.
- OpenAI's voice guidance asks for one short sentence before a slow tool and "only say an action was
  completed after the tool call succeeds", in the prompt only
  ([voice prompting guide](https://developers.openai.com/api/docs/guides/voice-prompting)). Jarvis enforces
  the same in code with the claim check. A Retell thread reports an agent that announced a transfer and
  never ran it ([thread](https://community.retellai.com/t/agent-speaks-the-transfer-announcement-but-never-executes-the-transfer-tool/3487)),
  the failure the hold prevents.
- No framework documents wake-word barge-in. Practitioner projects lower the threshold during playback or
  ignore the mic for a while after speech. Both make a real barge-in harder; Jarvis's per-sentence check
  leaves the threshold as it is and only guards the sentences that score above it.
- PipeWire's echo-cancel module removes what the PC plays from the microphone;
  [configuration.md](../configuration.md#speakers-and-other-apps-speech) gives the setup. Setting it up is
  the owner's choice, since it changes the PipeWire setup.

## Amendment (2026-12-03): no confirmation hand-off; a wake held while Jarvis works

[ADR 0041](0041-nothing-asks-before-an-action.md) removed every spoken and typed question, so these parts
of this record no longer describe the code (#41):

- "The loop joins the watcher before reading either kind of confirmation and starts it again when work
  resumes" (issue #41's paragraph). There is no confirmation to read. What remains is the join before
  the loop takes the microphone back: `VoiceWatch._end_speaking` sets the watcher's `done` event and
  joins its thread, under `_watch_lock`, before the loop reads frames for the next request, and a cue or
  a song's `making_sound` hook starts a watcher again for the rest of the request (`_watch`).
- "A confirmation question spoken over still ends at once and counts as no" (issue #60's paragraph) and
  "a question spoken over counts as no" (the decision's list). Speech over a question ends nothing as a no;
  it is held and heard like speech over any reply.

Unchanged: no frame is read by two threads. While a request works or is spoken only the watcher
(`jarvis-barge-in`) reads the microphone; the loop reads it again after the join. Tests with a microphone
that fails on a concurrent read cover a wake that cancels the work, a wake alone that holds and resumes
it, and the hand-back (`tests/test_voice.py`, `CheckingMic`). The owner's 2026-12-01 decision stands: a
wake word heard while Jarvis works holds the work to listen; a request ends it and is answered, and a wake
word with nothing after it within `RESUME_AFTER_S` lets the work go on.

## Amendment (2026-12-03): words said over Jarvis steer the request

The owner asked that a wake word heard while Jarvis works or speaks pause the reply, and that what
is said after it steer the request in flight rather than replace it: the model changes the rest of
the reply if it needs to, and acts on the words. Both the owner and PC audio can steer, but PC audio
only a request PC audio began, never one of the owner's; the owner always comes first.

Decided, all in code:

- **Pause.** As before, the wake word (or, with `audio.barge_in_mode = "speech"`, speech over the
  reply) holds the speech and the work while what follows is heard (`_hold_for_request`, at most
  `RESUME_AFTER_S` of silence first). The agent waits at its next step (`_cancelled_once_heard`).
  Nothing heard lets the reply go on from the sentence it cut.
- **Steer, not replace.** The words are made out on the watcher's thread while the work still waits,
  and handed to the request in flight (`VoiceSteer`, `Hooks.steer` with a `Steer` that carries whose
  words they are). The speech not heard yet is dropped; nothing more of the old answer is said while
  the words wait (`_silent`), and a song being made stops. The agent stops the answer it is writing
  (`Hooks.steering`), runs no call that has not started, and takes the words at its next step, after
  Jarvis's note of what was heard of the answer before them (`Steer.heard`). What was not heard is
  never shown to the model as said. The model then decides: carry on, change the rest, call more
  tools, or stop. Words said while the reply plays, after it was written, continue the same request
  (`Hooks.until_heard`): the agent waits for its reply to be heard before it keeps the turn, gives the
  request back the time it waited and a step budget for the words. A call already running finishes
  and its result is kept. One request, one `request` audit event, the words audited as `steered` with
  their origin.
- **Authority.** The owner's words steer any request. Over a request PC audio began they make it the
  owner's from then on (`Request.take_over`, audited `taken_over`; decided for the owner on
  2026-12-03): it acts with the owner's authority, and everything PC audio said in it (its first
  words and its steers) stays outside text with its origin, so ADR 0042's refusals apply as for any
  owner's request that read outside text: an action whose target came only from PC audio's words, or
  an effect only they asked for, is refused. The owner's words keep their own `pc_overlap` and
  `unchecked_audio` marks there. Words heard in PC audio steer only a request PC audio began and the
  owner has not taken over, and join as heard text in the same wrapper as its first words; over the
  owner's request they never steer it: the speech goes on, and `steer_refused` is audited. The agent refuses them too, whatever the voice
  sends. Words are PC audio's when PC audio held the same wake word or the speakers played them (the
  echo check), as for any microphone request. PC audio's own watcher holds and steers a reply to PC
  audio only from named apps (`audio.pc_audio_apps`); a wake word in PC audio never holds the owner's
  reply.
- **Marks.** The owner's words that come with a mark their request lacks (PC audio just played,
  `pc_overlap`; other audio no check could hear, `unchecked_audio`, #86 and #114) are not a steer:
  they end the request and are answered as a request of their own, so the refusals the mark brings
  hold. The same happens to words the request ended before taking. They are made out once.

Considered: keeping the old replacement (the work was thrown away and the owner had to repeat the
request); steering only at the next model call (the answer being spoken went on over the owner's
words); passing the unheard rest of the answer to the model (it would treat words nobody heard as
said); keeping a request PC audio began as PC audio's after the owner spoke over it (their own words
did not act, against the rule that they always do); tracing each call to the words it came from (ADR
0042's outside-text checks already refuse what only PC audio's words asked for).

Consequences: the agent keeps a voice turn, and condenses the conversation, only once its reply has
been heard, so a summary no longer overlaps the reply's playing; words said in the last moment of a
reply are answered on their own. The rest of this record still holds.

## Amendment (2026-12-03): the first sound as soon as it can be

The owner asked for the spoken reply to start as soon as it logically can. Measured with
`tools/voice_first_audio.py` (a paced scripted model at 60 tokens a second, the owner's median decode rate in
the audit log; the real agent, voice loop, Kokoro voice and own-voice check; a stand-in player that notes its
first byte), the wait from the model's first token to the first sample played was made of: the text up to the
end of the first piece; the line for a request taken (said 0.5 s into the work), when the answer's first piece
was ready while it played, since the answer was only synthesized after the line; the synthesis of the first
piece (on this PC about 0.11 s plus 5 ms a phoneme, so its length matters most); the own-voice wake check
(25 to 100 ms by length); and the player's start. What changed:

- A dash that sets off a clause (an em dash, or an en dash with space on both sides, once a word follows it)
  ends the first clause as a comma, semicolon or colon does; one beside a figure is a range and does not.
  An en dash after a term such as `x` or `**x**` stays with the next words so a subtraction expression
  can be read whole.
  Over the owner's 832 spoken replies, the 90th percentile of the first piece fell from 78 to 62 characters
  and the 99th from 151 to 114.
- The line for a request taken is not said once the model has begun writing the answer's words
  (`Hooks.answering`, told once per answer by the reply stream). An answer whose first piece comes while a
  line or cue plays is synthesized meanwhile and handed to the player as it ends (`Speaker.queue`'s `after`).
  Each piece waits for the cue to end, even if an earlier piece produced no audio. In speech barge-in
  mode the microphone keeps listening
  for the wake word during the cue. When a request is steered, the watcher clears the old speech before
  the agent can queue the corrected reply.
- Once the voice's rate is known, a new player is started as the sentence it is for begins to be
  synthesized, so its start-up overlaps the synthesis.

Kept, as what the first sound logically waits for:

- The white space after a sentence's end, which tells "3." from "3.5" (one token), and at least 24 characters
  before a first clause, so a first piece is worth a sound of its own.
- The own-voice check before a sentence plays: moving it after the first half second of playback would save
  its 25 to 100 ms but leave the guard to come after the sound has started.
- No cut at a conjunction ("and", "because"): after the dash rule, 29 of the 832 first pieces were still
  over 80 characters, 6 of them with such a word to cut at, and the cut can split a phrase ("their eyes |
  and ears").
- No player kept open between requests: an open `pw-play` keeps PipeWire's graph running, which uses CPU
  while idle (the product rule).

Measured on 2026-12-03 with `tools/voice_first_audio.py`, interleaving the code before and after the change
(4 rounds of 2 runs of 3 replies each, 24 requests a row; other work loaded the CPU, a load average of 5 to 21,
so absolute times are high), from the model's first token to the first sample, median and 95th percentile, in
seconds:

| First token after | Acknowledge | Reply | Before | After |
|---|---|---|---|---|
| 0.35 s | spoken | short | 1.40, 2.04 | 0.83, 1.01 |
| 0.35 s | spoken | long | 2.14, 2.46 | 1.17, 1.90 |
| 0.35 s | spoken | after a tool | 0.97, 1.58 | 0.87, 1.07 |
| 0.8 s | spoken | short | 0.99, 1.52 | 0.87, 1.01 |
| 0.8 s | spoken | long | 1.74, 2.46 | 1.11, 1.88 |
| 0.8 s | spoken | after a tool | 0.65, 1.07 | 0.59, 0.93 |
| 0.35 s | sounds | short | 0.78, 1.03 | 0.75, 1.05 |
| 0.35 s | sounds | long | 1.51, 2.19 | 1.08, 2.11 |
| 0.35 s | sounds | after a tool | 0.64, 1.05 | 0.64, 1.05 |

With sounds, a short reply and one after a tool are unchanged within the noise: what remains is the text of
the first piece, its synthesis and the own-voice check. The stand-in player starts in about as long as the
synthesis hides, so the gain of starting `pw-play` early, whose start-up was not measured (it would need the
owner's audio), is not in these figures.

## Amendment (2026-12-10): no mark for other audio

The `unchecked_audio` mark named above is gone: only `pc_overlap` makes the owner's words a request of their own, or is carried into a request they take over. With PC audio off or muted, a microphone
request is the owner's ([ADR 0056](0056-no-refusal-without-an-echo-check.md)).
