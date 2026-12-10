# Speech to text on another machine

Whisper needs about 1.8 GiB of graphics memory for every request. On a PC whose card is full of the local
model, that pushes the model off the card, or sends Whisper to the processor the model also uses. If you have a
second machine with a graphics card, it can do the transcribing: Jarvis sends it each recording and gets the
words back, and this PC only transcribes when that machine does not answer
([ADR 0057](adr/0057-speech-server.md)).

It serves everything Jarvis transcribes: spoken requests, PC audio, the web chat's microphone and the sound of
videos. The wake word, the voice and the model stay on this PC.

## What you need

- A Linux machine of yours with systemd and a graphics card Vulkan can use, with 2 GiB of its memory free.
- [Tailscale](https://tailscale.com) on both machines. The server has no password and no encryption of its own;
  Tailscale encrypts your voice on the way. Jarvis sends it only through Tailscale's link (`tailscale0`), so
  with Tailscale down no recording is sent. Without Tailscale, forward the port over SSH and set
  `http://127.0.0.1:<port>`.

## Set it up

On the other machine:

1. Install whisper.cpp with its Vulkan backend. On Ubuntu 26.04: `sudo apt install whisper.cpp
   libggml0-backend-vulkan`. Elsewhere, build `whisper-server` from
   [whisper.cpp](https://github.com/ggml-org/whisper.cpp) with `-DGGML_VULKAN=1` and correct the path in the unit.
2. Put the model in `/var/lib/jarvis-speech`. Copy the file Voxtype uses on this PC
   (`~/.local/share/voxtype/models/ggml-large-v3-turbo.bin`), or download it from the
   [whisper.cpp models](https://huggingface.co/ggerganov/whisper.cpp) and compare its sha256.
3. Copy [`deploy/speech/jarvis-speech.service`](../deploy/speech/jarvis-speech.service) to
   `/etc/systemd/system/`. Replace `@LISTEN@` with that machine's Tailscale address and `@CLIENT@` with this
   PC's (`tailscale ip -4` prints it).
4. `sudo systemctl daemon-reload && sudo systemctl enable --now jarvis-speech`. Its journal names the graphics
   card (`using Vulkan0 backend`); without that line the card was not found.

On this PC, set the address in `~/.config/jarvis/config.toml` and restart Jarvis:

```toml
[audio]
speech_server = "http://100.64.0.9:8178"
```

`jarvis doctor` says whether the server answers.

## What the unit allows

The kernel drops every packet that is not from the one address in `@CLIENT@`, so nothing else on your network
can use the server, and it cannot send anything elsewhere. Any program on this PC can: it could have its own
sound transcribed, or have the server load another model file and fail. The server runs as a user of its own
with no access to home folders, sees only the graphics card, holds at most 4 GB of RAM and writes no recording,
transcript or core dump. Its only files are the card's compiled programs, in `/var/cache/jarvis-speech`: without them the first
recording after a restart took 4.8 s, with them 0.5 s. The model stays loaded: about 1.8 GiB of graphics
memory, and no processor time between requests.

## When it does not answer

A machine that is off costs the first request half a second, then Jarvis leaves it alone for 30 s and uses
Voxtype here meanwhile. A failure is logged as a warning with its kind, never with the words.

At the wake word Jarvis sends the server half a second of silence. A card that has been idle for a few seconds
slows down, and its next recording took 0.2 to 0.4 s longer without that.

## Measured

2026-12-10: `large-v3-turbo`, whisper.cpp 1.8.3 (Vulkan) on an RTX 2060 (6 GB), reached over Tailscale with 5 ms
of delay, 334 recordings of real English conversation from [EdAcc](https://groups.inf.ed.ac.uk/edacc/) in three
accents. The time is what Jarvis waits, network included.

| Recording | Clips | Median | p90 |
|---|---|---|---|
| under 5 s | 148 | 0.26 s | 0.29 s |
| 5 to 10 s | 93 | 0.30 s | 0.33 s |
| 10 to 20 s | 77 | 0.37 s | 0.43 s |
| 20 to 30 s | 16 | 0.47 s | 0.54 s |

With several languages in `transcribe_languages`, Whisper listens twice, first for the language: 40 of the same
clips took a median of 0.56 s instead of 0.25 s.

Voxtype on the PC loads the model for every request: 0.8 s on a card with room, 1.5 s on the processor.

The words are as good as Voxtype's full window on this PC's card. Words wrong, with the 95 % interval:

| Accent | Clips | Server | Voxtype, full window |
|---|---|---|---|
| Israeli | 187 | 14.6 % (12.6 to 17.0) | 13.7 % (11.8 to 15.8) |
| US | 65 | 14.8 % (11.6 to 18.3) | 15.1 % (12.0 to 18.9) |
| British | 82 | 20.1 % (16.3 to 24.4) | 19.5 % (16.0 to 23.4) |

What it saves the local model is in [ADR 0057](adr/0057-speech-server.md): beside a Whisper run on this PC's
card the model wrote at 60 tokens a second instead of 79 and once stopped for 1.4 s; beside one on the second
machine it wrote at 77.
