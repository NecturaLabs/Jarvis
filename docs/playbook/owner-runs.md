# Manual checks

Use these optional checks to investigate a problem or try a feature on your own setup. If you
notice a problem, report what happened and what you expected.

## Voice latency

With the model loaded, time from the end of a spoken request to the first word of the reply.
Compare a quick question with one that needs a tool. The audit log has timing for each stage.
See [Models and latency](../models.md) and [First-audio timing](README.md#first-audio-timing).

## Wake feedback

Say the wake word, then stay quiet. The default `audio.acknowledge = "spoken"` gives a short
spoken greeting, then a low note if no request follows. With `"sounds"`, listen for the wake
chime and for the cue when you finish speaking. For a slow request, listen for a progress line.
`audio.working_line_s` sets the delay for timed updates. Jarvis can also announce a slow tool as it starts.
See [Audio configuration](../configuration.md#audio-microphone-wake-word-speech-and-voice).

For wake word misses and false wakes, see the benchmark in [Wake training](wake-training.md).

## Interruption and follow-up

- While Jarvis is giving a long reply, say the wake word and a new request. The reply should stop
  and Jarvis should answer the new request.
- Say only the wake word over a reply, then stay quiet. Jarvis should resume the reply after
  about two seconds.
- Play a reply on speakers without speaking. Jarvis's own voice should leave the reply playing.
- After a spoken reply, try a follow-up within `audio.follow_up_s` (six seconds by default).
  Then try again after that window and use the wake word to start the next request.
- If you use the [Omarchy bar plugin](../configuration.md#the-omarchy-bar-plugin), watch its icon
  change through a request.

## Tool boundaries

Try an enabled tool with a harmless action such as pausing music. It should act without asking
for confirmation. Try that tool with its class set to `deny`. Jarvis should refuse. Restore
your preferred setting afterwards. See [ADR 0041](../adr/0041-nothing-asks-before-an-action.md).

## Service and desktop checks

See [Service units](README.md#service-units) for checks under desktop load and
[Session transitions](session-transitions.md) for lock, suspend, microphone loss and a missing
model drive.

## Install and update

On a spare account, follow the [installation instructions](../../README.md#install), check
`jarvisctl doctor` and try updating to a newer commit.

## Spotify

On your own Spotify setup, try playing a track, album, playlist and liked songs by voice. Try
pausing, skipping, changing the volume, queuing a song and asking what is playing.

## Research

Ask for a sourced answer. Open the cited sources and check that they support the answer.

Ask for an in-depth voice search. Listen for two or three short updates in your chosen persona
while Jarvis searches and reads. Each should report a different checkpoint and finish before the
answer starts. Compare with a quick question that needs one look-up.
