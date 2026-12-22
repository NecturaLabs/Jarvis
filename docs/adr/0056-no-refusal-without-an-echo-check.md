# ADR: A microphone request is the owner's when no echo check can run

**Status:** accepted; amended by [ADR 0078](0078-callers-talk-to-the-terminal-client.md) (2026-12-23): the voice service no longer listens to PC audio, and checks for an echo only while `jarvis --pc-audio` runs
**Date:** 2026-12-10
**Amends:** [ADR 0008](0008-speak-while-writing-and-barge-in.md),
[ADR 0033](0033-serious-actions-and-coding-commands.md), [ADR 0041](0041-nothing-asks-before-an-action.md),
[ADR 0042](0042-outside-text-steers-no-side-effect.md), [ADR 0043](0043-sandbox-environment.md)

## Context and problem statement

The echo check (#86) tells a caller's voice from the speakers apart from the owner's, and it needs the PC audio
Jarvis hears. With `audio.listen_to_pc` off (the default) it cannot run. Since 2026-12-03 (#114) such a request was
marked `unchecked_audio` when another program played audio, or when that could not be told, and a serious call or a
download was refused for it. Since 2026-12-09 a mute of PC audio brought the same mark, and a request within 10 s
of PC audio that was then muted was marked `pc_overlap`, which refuses shell commands and more.

The refusals fell on the owner: with music on, their own words were refused until they paused it. The owner asked
on 2026-12-10 for these refusals to go.

## Considered options

1. Remove the mark and every refusal it brought; treat muted PC audio as PC audio not listened to.
2. Remove it only while PC audio is muted, and keep it with `audio.listen_to_pc` off.
3. Keep it behind a setting.

## Decision outcome

Chosen option: 1. The case is the same with PC audio muted or off, and a refusal kept for one would be the
refusal the owner asked to lose. A setting would keep code nobody uses.

- With PC audio off or muted, a microphone request is the owner's, whatever else plays. Serious calls and
  downloads run, and words said over a reply steer it.
- A request during which, or within 10 s before which, PC audio was muted gets no echo check and no `pc_overlap`.
- Jarvis no longer reads whether other audio plays for a request. It still does for the follow-up window
  (`audio.follow_up_over_audio`) and for speech over its own voice.
- These stay: with PC audio heard, the echo check and its `pc_overlap` mark; the refusals of words heard in PC
  audio, of scheduled serious calls, and of what outside text steered (ADR 0042).

## Consequences

- **Good:** the owner's own requests act while music or a video plays. One mark and its PipeWire readings at each
  wake word are gone.
- **Bad:** with PC audio off or muted, a voice from the speakers that says the wake word and a serious request is
  obeyed as the owner's. `audio.listen_to_pc` on and not muted is the protection against it.
- **Bad:** the same holds for about 10 s after PC audio is unmuted, and for a caller heard just before a mute.
  The microphone's copy of their words counts as the owner's for the shell, a hand-off to the chat, a playlist
  change and a download, unless both heard the same wake word. The audit log's `request` event says
  `pc_echo: "muted"` for such a request; nothing refuses on it.

## Related

- [ADR 0041](0041-nothing-asks-before-an-action.md): its amendment of 2026-12-03 is withdrawn
- [ADR 0033](0033-serious-actions-and-coding-commands.md): the same amendment there is withdrawn
- [ADR 0008](0008-speak-while-writing-and-barge-in.md): only `pc_overlap` now makes the owner's words a request of their own
- [ADR 0042](0042-outside-text-steers-no-side-effect.md) and [ADR 0043](0043-sandbox-environment.md): each named the
  refusal in passing
- [ADR 0003](0003-pc-audio-is-not-the-owner.md): the echo check itself is unchanged
- `packages/jarvis-host/src/jarvis_host/voice/request.py`, `packages/jarvis-host/src/jarvis_host/voice/steer.py`, `packages/jarvis/src/jarvis/agent/gate.py`, `docs/configuration.md`
