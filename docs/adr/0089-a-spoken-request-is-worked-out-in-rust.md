# ADR: Work out a spoken request in Rust, beside Python's microphone and voice

**Status:** proposed
**Date:** 2026-12-24

## Context and problem statement

The voice service is Python. Its agent loop, its tools' glue and its memory have been moved to Rust piece by piece,
and `jarvisctl -p` and Jarvis Web already answer whole requests without Python. The voice still needs Python for the
microphone, the wake word, the speech models, the speaker and all that is timed around them. Where is the line between
the two?

## Considered options

1. A program that works out each request, `jarvis-tools`, over a private socket. Python says which words were said, how
   they were heard, and when to stop. The program says what to say.
2. Move the audio to Rust first. The speech models and their timing are the largest part and gain nothing from it now.
3. Keep Python's loop and ask Rust for more of its steps. Python's memory and rules would stay for good.

## Decision outcome

Chosen option: 1, because the line lies where little passes: words in, sentences out.

- One JSON object is one line, and `contracts/voice_agent.json` holds each kind of line. Both languages are tested
  against it. A line that makes no sense ends the program, and the service says that the request got lost. It is never
  made again, as its tools may have done something.
- **Whose words they are is said by the service alone**, by how they were heard, and never read from the words.
- `program` under `[agent]` chooses: `"python"` is the loop as it was, `"rust"` this program. Python's own agent then
  answers nothing.

### Whose request it is

- Beside the words the service says how they were heard: from the microphone, in the PC's own sound, or for a schedule.
  It says as well whether the owner's grant for PC audio held when they were heard, and who else had joined a request
  that was handed over. The program refuses a request whose marks make no sense together, such as a grant for a
  schedule.
- Only the owner's own words count as asked for. The words of PC audio, with a grant or without, and those of a
  schedule never do.
- Each part that joins a request keeps its own origin. A request that somebody heard in PC audio joined follows the
  rules for PC audio from there on. When the owner's words take over a call's request and the call's sound ran over
  them, the program holds that against them: nothing serious is done.

### A call's conversation

- What is heard in PC audio has a conversation of its own, which is kept in memory only and never written to the
  file. It is forgotten five minutes after its last answer, with the owner's own conversation, and in another style.
- A request of the owner soon after an answer to a call is shown that exchange, marked as heard from others.

### The conversation

- The program keeps the conversation in the file of ADR 0035, `conversation.json`, with the same lock, and Python opens
  it no more. The chat window that shared it is gone, so the file is the voice's own: a summary that an earlier
  version kept for the voice alone is read once, and none is written. Who writes the file or deletes it meanwhile is
  still noticed before each request: what the file holds counts, and turns that it never had follow it.
- A file that somebody deleted is a conversation that ended, so the tools forget what they kept of it, too.

### The mode, the profile and what changes meanwhile

- The program follows the mode that all of Jarvis shares, leaves a coding mode that nobody used for long, and changes
  it for the user's own request, as `jarvisctl model` does.
- The service says at the start which profile it runs in. After the user chose the other one, each request is answered
  with that, without the model, until the service was started again.
- The settings are read once, at the program's start, but for what they say of the user: a tool changes that, so it is
  read again when the file changed. With each request, and with each reading ahead, the
  service says what it changed since: the voice it speaks in, and whether it hears the PC's own sound.

### Reading ahead

- At the wake word the service has the program ask the model for what the next request begins with. The question is the
  request's own but for the words, so the server reads it once. It is read on a thread of its own. A request that comes
  meanwhile is made ready beside it, and only its question to the model waits.
- Nothing is read ahead while a request runs or another reading does.

### Pictures of a watch

- A watch (`pc_watch`) takes its pictures in the service and has the program ask the model whether one shows what the user
  named. The question begins like a request's own, so the server need not read the instructions and tools again. It has no
  part of the conversation, runs no call and leaves nothing behind.
- A request may begin meanwhile. While one runs, nobody looks, and the watch asks again at its next check.

### Words over a request

- The service says once that words wait. The program asks for them where the request can take them: while the model
  writes, before a call begins, or after the calls that run. It asks after its last sentence, too, and waits until that
  was heard. Words that it did not take are the next request.
- A call that was decided before the words came is not made. The model reads them first.
- Words over the sentence that says why there is no answer begin the request again, but only when it did nothing yet:
  a second run would do the same again. Python's loop began it again in either case.
- A program that is told to stop has 30 seconds to end, or to say that a tool or a change of mode still runs. Then the
  service starts another, and the request counts as stopped.

### Downloads

- A download (`media_download`) goes on in the program after its request, also when the user stops that one. The
  program says when it begins and, in one line, how it ended, and the service says that line like a notice.
- When the program ends with a download under way, the service says that the download failed.

### Spotify

- The program loads the user's library at its start and once in each `library_refresh_s`, so that no request waits for
  it. Python still loads its own, for the names that help the speech model.
- A name that was heard wrongly is found by how it sounds. The program asks the speech service for that (ADR 0069), and
  goes by the spelling alone while that service is gone.

## Consequences

- Good: one loop, one gate and one set of tools for every front of the PC.
- Bad: until Python's loop is deleted, each change to it is made in both languages.

## Amendment (2026-12-24): Python's loop is deleted

`jarvis-tools` works out every spoken request. Python's agent loop, its gate and the code that ran the engine beside
them are gone, and so is the choice: `program`, `engine` and `engine_program` under `[agent]` and `gate` under `[tools]`
are no longer read. A file that holds one still loads, with a notice, whatever it says.

Without a usable program Jarvis says that it cannot work on requests. Nothing takes the program's place, as Python's
loop would have to be kept in step with it for that.

## More information

- [0035](0035-one-session-for-voice-and-chat.md), [0081](0081-one-definition-of-the-settings.md),
  [0086](0086-the-gate-moves-to-rust.md)
