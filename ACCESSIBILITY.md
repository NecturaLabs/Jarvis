# Accessibility

Jarvis is a voice agent, so it is built for people who can speak and hear, and that leaves out others. This
page says what it offers today, what it does not, and where the gaps are tracked.

## Voice

- You wake Jarvis with the spoken phrase "Hey Jarvis" and speak a request; it answers aloud. There are no
  desktop notifications. To type and read instead, see below.
- Jarvis is built for English: it listens for English by default (`audio.transcribe_languages`; the default speech-to-text
  model, `audio.transcribe_model`, is `large-v3-turbo`) and the wake word is English.
- You can tune it to your speech in [docs/configuration.md](docs/configuration.md): `audio.wake_threshold`
  (how readily the wake word fires), `audio.end_silence_s` and `audio.no_speech_timeout_s` (how long a pause
  Jarvis waits through, and how long before it gives up), `audio.max_utterance_s` (the longest request)
  and `audio.speech_speed` (how fast it speaks).
- The voice service asks nothing before an action, so it never needs a spoken yes or a key press.

## Without speaking or hearing

The terminal client, `jarvis`, takes typed requests and prints the replies. It signs in to a Jarvis Web server.

- Replies are formatted (headings, lists, tables, code) and shown as they are written. Ctrl+O shows more of
  the work.
- A typed request is answered in writing, unless you set `client.speak_replies`. `jarvis --no-voice` turns
  off the microphone and spoken replies.
- `jarvis -p "<text>"` sends one request and prints the reply, with no audio device needed. On the computer
  that runs the voice service, `jarvisctl -p "<text>"` does the same with the local model.
- `jarvis listen --no-speak` prints the replies to spoken requests without playing them.

## Keyboard only

Every control has a key, and setup and every command run from the terminal
([README](README.md#everyday-commands)). Selecting part of a reply to copy it uses the pointer. In the
terminal client Enter sends, Shift+Enter or Alt+Enter (or a backslash then Enter) starts a new line, Esc
stops a reply, ↑ and ↓ bring back earlier requests (kept between sessions), `/` lists the commands as you
type (Tab completes one, `/help` shows the keys), Shift+Tab changes permissions, Page Up and Page Down
scroll, Ctrl+C clears the input (twice on an empty one leaves), and `/quit` or Ctrl+D on an empty line
leaves. `/config` changes settings with the arrow keys and Enter. By default the client asks before it runs a
command, and you answer with the keyboard.

## The terminal client

- It uses your terminal's font, size and zoom. With `TERM=dumb`, or a terminal it cannot redraw, it switches
  to line-based prompts with speaker labels, numbered choices and no terminal art. No screen reader has been
  tested.
- With `NO_COLOR` set it uses no colour: focus, selection and formatting show through markers and text
  attributes, and the working indicator stays still.
- Text from outside, such as song names, is shown with control characters removed.

## Known gaps

Tracked in [issues](https://github.com/NecturaLabs/Jarvis/issues): interrupting Jarvis by voice (#13). Not
tracked yet: a screen-reader test of the terminal client.

To report a barrier, file a [bug](https://github.com/NecturaLabs/Jarvis/issues/new/choose) naming the
assistive technology, terminal, operating system and the step that fails, or start a
[discussion](https://github.com/NecturaLabs/Jarvis/discussions) if you are not sure it is a bug.
