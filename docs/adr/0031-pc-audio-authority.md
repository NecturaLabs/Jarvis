# ADR: Grant persistent tool access to monitored PC audio

**Status:** accepted; amended 2026-11-30 (below, #81); amended by [ADR 0033](0033-serious-actions-and-coding-commands.md) (2026-11-29): `jarvis pc-audio --authority on|off` sets the same grant, and a serious action heard in PC audio is refused even with the grant
**Date:** 2026-11-28
**Amends:** [ADR 0003](0003-pc-audio-is-not-the-owner.md)

The owner can ask Jarvis by microphone to give the monitored PC-audio sources their tool access.
The direct microphone request grants or revokes access on its own. Requests from PC audio and
scheduled jobs cannot change the grant. Outside text that came in with the request itself (a
web page, a file, a paste) blocks a grant; outside text only remembered from earlier turns does
not, since a grant follows a web search in most talks. A grant already in force is reported as
on and changes nothing. The tool records the source and the grant or revocation in the audit log.

The grant stays on until the owner revokes it. The voice service saves it in the private
`pc-audio-authority.json` state file and restores it only for the same monitored sources. A
request has to be heard after the grant starts. Scheduled requests keep the authority of their
original source. The separate `audio.pc_audio_grant_s` window still applies to the ordinary
approval of an individual PC-audio request.

Every request still carries its original source in the agent and audit. A granted request can
use tools that ordinarily need owner authorization, subject to their configured classes, file
boundaries, action limits and confirmations. It stays out of the owner's conversation and cannot
change audio authority or hand its words off to chat as the owner's. Anyone or any recording on
the monitored streams can make a request during the grant.

## Amendment (2026-11-30): what a granted call may do

On 2026-11-29, callers under the grant took screenshots of the owner's screen (once for a stranger
asking for the owner's card number), closed the owner's game window and switched Jarvis's language.
The owner decided (#81) that a granted call keeps answers, music, the PC's sound, searches and
everyday look-ups, and that every other operation asks the owner by voice for each call, even with
`boundaries.bypass_consent` on and right after a yes. The list is an allowlist in code
(`agent.HEARD_FREELY`), so a new operation asks until it is added. The owner chose no limit on what
callers may make Jarvis say.
