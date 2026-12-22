# Speech to text on another machine

Whisper needs about 1.8 GiB of graphics memory for every request. On a PC whose card is full of the local
model, that pushes the model off the card, or sends Whisper to the processor the model also uses. If you have a
second machine with a graphics card, it can do the transcribing: Jarvis sends it each recording and gets the
words back. Once you name it, only that machine turns speech into text: this PC does not do it instead when the
machine is off ([ADR 0057](adr/0057-speech-server.md)).

It serves everything Jarvis transcribes: spoken requests, PC audio, the web chat's microphone and the sound of
videos. The wake word, the voice and the model stay on this PC.

## What you need

- A Linux machine of yours with systemd and a graphics card Vulkan can use, with 2.1 GiB of its memory free.
- [Tailscale](https://tailscale.com) on both machines. The server has no password and no encryption of its own;
  Tailscale encrypts your voice on the way. Jarvis sends it only through Tailscale's link (`tailscale0`), so
  with Tailscale down no recording is sent. Without Tailscale, forward the port over SSH and set
  `http://127.0.0.1:<port>`.

## Set it up

On the other machine:

1. Install whisper.cpp with its Vulkan backend. On Ubuntu 26.04: `sudo apt install whisper.cpp
   libggml0-backend-vulkan`. Elsewhere, build `whisper-server` from
   [whisper.cpp](https://github.com/ggml-org/whisper.cpp) with `-DGGML_VULKAN=1` and correct the path in the unit.
2. Put the model, `large-v3` compressed to `q5_0`, in `/var/lib/jarvis-speech` ([why this one](#which-model)).
   Make it from OpenAI's own file, whose address is in
   [`whisper/__init__.py`](https://github.com/openai/whisper/blob/main/whisper/__init__.py) (the long part of
   the address is its sha256). With clones of `openai/whisper` and `whisper.cpp`, and Python with `torch` and
   `numpy`:

   ```sh
   python whisper.cpp/models/convert-pt-to-ggml.py large-v3.pt whisper .
   whisper-quantize ggml-model.bin ggml-large-v3-q5_0.bin q5_0
   sudo install -Dm644 ggml-large-v3-q5_0.bin -t /var/lib/jarvis-speech
   ```

   The result's sha256 is `d75795ecff3f83b5faa89d1900604ad8c780abd5739fae406de19f23ecd98ad1`, the same as
   `ggml-large-v3-q5_0.bin` among the [whisper.cpp models](https://huggingface.co/ggerganov/whisper.cpp), so
   downloading that gives the same file. For another Whisper model, name its file in the unit.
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

`jarvisctl doctor` says whether the server answers.

## What the unit allows

The kernel drops every packet that is not from the one address in `@CLIENT@`, so nothing else on your network
can use the server, and it cannot send anything elsewhere. Any program on this PC can: it could have its own
sound transcribed, or have the server load another model file and fail. The server runs as a user of its own
with no access to home folders, sees only the graphics card, holds at most 4 GB of RAM and writes no recording,
transcript or core dump. Its only files are the card's compiled programs, in `/var/cache/jarvis-speech`: without them the first
recording after a restart took 4.8 s, with them 0.7 s. The model stays loaded: about 2 GiB of graphics
memory once it has heard a few recordings, and no processor time between requests.

## When it does not answer

Nothing is transcribed on this PC instead. A recording whose connection fails or breaks off, or that the server
fails on (a 5xx), is sent once more half a second later. An answer is waited for 20 s and a little more for long
recordings, and a late one is not asked for again. A machine that is off costs a recording about 1.5 s before
Jarvis gives it up.

Then Jarvis says that it can't reach what turns speech into text, Jarvis Web says speech is unavailable, and a
video's transcript marks the parts it could not get. The next recording is sent again. A failure is logged as a
warning with its kind, never with the words.

At the wake word Jarvis sends the server half a second of silence. A card that has been idle for a few seconds
slows down, and its next recording took 0.2 to 0.4 s longer without that. That ping, and the words shown while
you still speak, are tried once and left out for 5 s after a failure, so they never hold up a recording.

## More than half a minute

Whisper hears 30 seconds at once. Asked for no timestamps, `whisper-server` starts the next window exactly
30 seconds later, whatever the model wrote of the last one, so the end of a sentence at each window is lost. Jarvis
therefore cuts a longer recording itself (`parts` in `audio/speechserver.py`) at quiet moments into parts of at most
half a minute and sends them one after another, so a spoken request can go between two parts of a video's minute.
A part that holds only a phrase Whisper writes for silence ("Thank you.") adds nothing, even if it was said.
One minute of continuous reading (60 recordings, 33 readers, LibriSpeech `test-other`), with the setup below:

| | Words wrong | Words missed | Wait, median | Longest wait |
|---|---|---|---|---|
| Sent whole | 17.1 % | 14.1 % | 3.0 s | 4.1 s |
| Sent in parts | 3.3 % | 0.3 % | 3.5 s | 4.2 s |

Asking for timestamps instead keeps those words, but now and then Whisper then repeats a line for the rest of the
window: without beam search, 48 minutes of joined conversation came back with as many words wrong as before, and
one answer took 7.9 s.

## Which model

`large-v3` compressed to `q5_0`, in whisper.cpp, with beam search (`--beam-size 5`): nothing measured
hears names better, on ordinary speech nothing beats it by more than chance, and it leaves room for other work on
the card.

Measured on 2026-12-10 on the RTX 2060 (6 GB) below, every model made from OpenAI's own files. **Names**: 770
synthetic requests (six Kokoro voices, noise at 10 to 20 dB SNR) for 385 artists, spelled right, without
[the hint](configuration.md). **Talk**: words wrong in the 334 EdAcc recordings described under [Measured](#measured).
**Reading**: words wrong in 165 sentences by the 33 LibriSpeech readers. **A minute**: the 60 recordings above, in
parts. The programs are whisper.cpp 1.8.3 (Vulkan) and faster-whisper at `6cb639e` (CUDA). The wait includes the
network, through an SSH tunnel.

| Model | Program | Beam | Names right | Talk | Reading | A minute | Wait, under 5 s | 10 s or more | Graphics memory |
|---|---|---|---|---|---|---|---|---|---|
| **`large-v3` `q5_0`** | whisper.cpp | **5** | 475 | 14.4 % | 4.0 % | 3.3 % | 0.43 s | 0.94 s | 2.0 GiB |
| `large-v3` `q5_0` | whisper.cpp | no | 465 | 15.1 % | 4.3 % | 3.4 % | 0.33 s | 0.63 s | 1.8 GiB |
| `large-v3` `int8_float16` | faster-whisper | 5 | 471 | 14.9 % | 3.9 % | 3.3 % | 0.43 s | 0.84 s | 2.0 GiB |
| `large-v3-turbo` | whisper.cpp | 5 | 444 | 14.6 % | 3.9 % | 3.6 % | 0.25 s | 0.45 s | 1.9 GiB |
| `large-v3-turbo` | whisper.cpp | no | 439 | 15.8 % | 3.8 % | 3.7 % | 0.22 s | 0.34 s | 1.8 GiB |

- **`large-v3` against turbo, both with beam search**: 31 more names right (95 % interval over artists, 14 to 49),
  and 47 more (26 to 68) with the hint Jarvis sends with a spoken request. Counting a near spelling as right,
  653 against 639, which is within chance without the hint and not with it (666 against 641). On ordinary speech
  the two are level.
- **Beam search** gets 10 more names right (1 to 20) and 0.7 points fewer words wrong, for 0.1 s more on a short
  request and 0.3 s on a long one. A request is transcribed while its end is still waited for
  (`audio.transcribe_early`), so most of that is never waited for.
- **faster-whisper** hears as well and is no faster. It has no server, so Jarvis would have to ship and maintain one.
- **Compression**: `q8_0` (2.6 GiB) was within chance of `q5_0` on 350 of the names and on talk. So was `large-v3`
  uncompressed (3.5 GiB) on 150 of the names and on talk, without beam search.
- OpenAI's own program gave the same words as faster-whisper in 428 of 430 recordings, so the converted models are
  faithful. `large-v2`, `medium.en` and `small.en` got 2.0 to 2.1 points more of the
  words wrong than turbo there.
- **Room on the card**: beside it, a media server's own transcoder converted three 4K HDR films to 1080p at once, or two
  from 4K to 4K, at playing speed, and a short request took 0.03 to 0.06 s longer beside the
  three. One film more failed for lack of memory. Turbo would leave 0.2 GiB more, less than one film takes (1 to
  1.4 GiB).
- **Silence and noise**: without the hint it wrote something other than the phrases Jarvis drops ("Thank you.") for 6
  of 40 recordings of noise (turbo 8). With the hint it was 23 (turbo 7): a wake word followed by noise alone is
  likelier to become a request. The hint's own words are dropped.

What these sets can't tell: the names are said by synthetic voices that mispronounce some, the 334 recordings of
talk come from six speakers, one of whom said 187, and all of it is English.

## Measured

2026-12-10: the setup above, reached over Tailscale with 5 ms of delay, 334 recordings of real English conversation
from [EdAcc](https://groups.inf.ed.ac.uk/edacc/) in three accents. The time is what Jarvis waits, network included.

| Recording | Clips | Median | p90 |
|---|---|---|---|
| under 5 s | 148 | 0.44 s | 0.55 s |
| 5 to 10 s | 93 | 0.61 s | 0.76 s |
| 10 to 20 s | 77 | 0.92 s | 1.19 s |
| 20 to 30 s | 16 | 1.37 s | 1.70 s |

With several languages in `transcribe_languages`, Whisper listens twice, first for the language: 40 of the
recordings under 5 s took a median of 0.86 s instead of 0.45 s.

Voxtype on the PC loads the model for every request: 0.8 s on a card with room, 1.5 s on the processor, with
`large-v3-turbo`. Both running that model, Voxtype and the server heard these recordings equally well.

What it saves the local model is in [ADR 0057](adr/0057-speech-server.md): beside a Whisper run on this PC's
card the model wrote at 60 tokens a second instead of 79 and once stopped for 1.4 s; beside one on the second
machine it wrote at 77.
