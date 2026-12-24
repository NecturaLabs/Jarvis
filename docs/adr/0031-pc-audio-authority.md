# ADR: Grant persistent tool access to monitored PC audio

**Status:** accepted; amended 2026-11-30 (below, #81, and the revoke amendment) and 2026-12-01 (a grant waits for the confirm key); amended by [ADR 0033](0033-serious-actions-and-coding-commands.md) (2026-11-29): `jarvis pc-audio --authority on|off` sets the same grant, and a serious action heard in PC audio is refused even with the grant; amended by [ADR 0041](0041-nothing-asks-before-an-action.md) (2026-12-02): nothing asks before an action; amended 2026-12-03 (below, #99 and #117); amended by [ADR 0043](0043-sandbox-environment.md) (2026-12-03): in the sandbox, a contained operation needs no grant; amended by [ADR 0078](0078-callers-talk-to-the-terminal-client.md) (2026-12-22): the terminal client's mode for callers has a list of tools and no grant and (2026-12-23) the voice service no longer listens to PC audio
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
The owner decided (#81) that the grant stays full authority, and that Jarvis refuses what would harm
the owner instead: a call never changes the volume (`agent.HEARD_NEVER_CHANGES`: the PC's and
Spotify's; reading it is allowed), a serious action stays refused, and a call may close a window or
stop a program only when a request heard in PC audio opened it (`pc.spawned.CallerSpawns`, filled by
`open_app`, checked by `pc_window_close` and `stop_process`). The owner chose no limit on what callers
may make Jarvis say.

Amended again (2026-11-30, the logic audit, PCD-1, PCD-2, PCD-8): what a call opened is kept by
identity, not by label, because Hyprland reuses window addresses and the kernel reuses PIDs. A window
is the call's only with the same address, stable id, class and PID, and is forgotten once a listing no
longer shows it; a program is the call's only with the same PID and start time, and only if it
started after the call asked for it (a single-instance program that only showed a new window stays
the owner's). The same rule now covers `pc_window`: a call may focus, move, float or fullscreen only a
window one of its requests opened, as for closing. A caller who opened a program can still arrange
it; the owner's own windows stay the owner's.
Stopping the fullscreen program itself stays allowed: a frozen fullscreen game is a reason to stop it,
and the strong question names it; `stop_process` refuses only a program with a window beside another
program's fullscreen window, and any program while Hyprland does not answer. Two races stay open, as
the design cannot close them: a window or program may be replaced between the last check and Hyprland's
dispatch by address (milliseconds), and a window of the same program that the owner opens during
`open_app`'s wait (up to about 16 seconds) is recorded as the call's.
## Amendment (2026-11-30): a revoke holds under bypass

On 2026-11-30 the owner revoked the grant three times in two minutes while callers kept playing and
replacing music: with `boundaries.bypass_consent` on, the yes an ungranted call's action needed
was skipped like any other. The owner decided that a revoke simply stops calls from acting.
Bypass is the owner's consent to their own requests, never a caller's: with it on, an action from a
call without the grant that would need a yes is refused (`agent._HEARD_UNGRANTED`, audited as
`tool_denied`), not run. Answering and look-ups that need no yes still work. With bypass off, such an
action is asked about as before, so the owner's no stops it.

## Amendment (2026-12-01): a grant waits for the confirm key

Jarvis hears the owner's microphone and PC audio separately and has no echo cancellation, so a
caller's voice played through the speakers can reach the microphone and run as the owner's own
speech, "yes" included. The grant was `safe` and gated only by the request's origin, so an echo
could have given callers full authority. The grant is now a serious call
(`Operation.serious`, [ADR 0033](0033-serious-actions-and-coding-commands.md)) of an operation
shipped as `strong`: it is asked about whatever the consent mode (`boundaries.bypass_consent`
included), and it waits for the confirm key, which a voice cannot press. Where there is no key (the
chat window, `jarvis ask`) a grant is refused; `jarvis pc-audio --authority on` is the way there.
A revoke stays unasked: it only removes authority, so `Operation.unasked` lowers it to `safe`
(`policy.decide` now lowers a `strong` as well as a `confirm` for an operation that names such a
call; none did before). An owner who sets `boundaries.classes.pc_audio_authority` to a lower class
gets a spoken question for a grant instead of the key, never none: a serious call is always asked.
The check stays at the operation, so it still fails closed.

## Amendment (2026-12-02): nothing asks before an action

The grant no longer waits for the confirm key, and its time limit (`audio.pc_audio_grant_s`) is gone with the other question settings (ADR 0041): a grant made by microphone stays on until revoked. Without it a caller still changes nothing.

## Amendment (2026-12-03): playlist changes have their own switch

The owner decided (#99) that a playlist is changed for the owner's own request, and for anyone else
only with a separate switch that is off by default and has no link to this grant. With
`spotify.playlist_changes` on, `spotify_library`'s `add_to_playlist` refuses in code, before Spotify is
asked anything, any request that is not the owner's own and present: one heard in PC audio under
the grant, a microphone request PC audio played over (`Request.pc_overlap`, as the shells refuse
it), a scheduled one, and one begun by the note that a question went unanswered.
`spotify.playlist_changes_by_others` lifts that refusal; a request heard in PC audio without the
grant still changes nothing, as before. A request that read outside text still counts as the
owner's own, as for the other lasting changes ADR 0041 lists. Granting or revoking PC-audio authority
never changes it, and it never widens the grant. It is a config key rather than a spoken grant, so
no voice in the room can turn it on; each start of the voice service records it while it is on.

## Amendment (2026-12-03): how Jarvis talks is the owner's alone

Decided on the owner's delegation (#117). `set_persona` changes the style and the reply language of
the owner's own Jarvis, for every later request, so a caller under the grant had changed the
language for the owner too. It is now refused in code for any request that is not the owner's own
and present: one heard in PC audio, granted or not, a microphone request PC audio played over
(`Request.pc_overlap`), a scheduled one, and one begun by the note that a question went
unanswered. This replaces the owner's decision of 2026-12-02 that a caller under the grant could
set a style held for the call only. A language changes only when the owner's own words in the
request name it, in English, in the language itself or by its code (`speechlang.named_in`): a value
check like the web tools' address check, with no list of how a request is phrased, so a misheard
word the model reads as another language changes nothing. The sandbox ([ADR 0043](0043-sandbox-environment.md))
is the one exception: its persona is its own, so a contained call from PC audio there may set it.

## Amendment (2026-12-10): only a window that may be a game is spared

The window, program and browser rules spared any fullscreen window, so a fullscreen editor kept
every program from opening and the owner was told it could crash. They now spare one that may be a
game (`host-rs/tools-desktop/src/game.rs`): every fullscreen window except one whose class belongs to an installed
program whose desktop entry names no game, or is one of Omarchy's terminal windows or a web app's. A
window Hyprland lists as a game (its content type, or the `game` tag Omarchy's window rules set) is
always spared. A window whose program is not known still counts as a game,
so a missing or odd entry refuses as before. A native game that Omarchy does not tag, whose entry lacks the `Game`
category and that neither Wine nor Steam starts, is no longer taken for a game, so it is not protected. Stopping a program while Hyprland does not answer
is still refused.

## Amendment (2026-12-23): a window is the call's only when it is known to be

The second of the two races of the logic audit (2026-11-30) is closed: which window `open_app` opened is no longer
judged by its program alone.

- A program opened for a request heard in PC audio is started with a random mark in its environment
  (`JARVIS_OPENED`), which all that it starts inherits. A window is the call's only when its process has that mark
  (`pc.spawned.carries`, read from `/proc`).
- It must also be the only window of the program that shows. Of two, nobody can tell which one is the call's.
- Otherwise the window is neither moved nor recorded, so the call cannot close what it opened itself. That is the
  smaller harm. It is always so for a program that was running already and only shows another window: a web page of
  a running browser, a game that a running Steam starts.

For the owner's own requests too, a window is moved only when it is the only one that shows. The first of the two
races stays: a window may be replaced between the last look and Hyprland's dispatch by address. The windows are now
the last thing that is read before a command.

A program is stopped for such a request only when all its windows are the call's, those of its children and of
their terminal sessions too, as they all close with it. A window whose process is not known counts as one of them. This is looked at when the stop is
prepared and again just before the signal (`contracts/cases/stops_opened.json`).
