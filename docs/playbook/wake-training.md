# Training and benchmarking wake words

How to train a LiveKit wake word model for Jarvis, score it, and decide whether it replaces or joins the ones in
use. The results of the last run are in [models.md](../models.md#wake-word-and-end-of-speech).

## What you need

- **A training machine** with a CUDA GPU or an Apple silicon Mac. A 6 GB card is enough: one phrase trains in
  about 13 minutes.
- **The Jarvis PC** needs no GPU for detection: three models in Jarvis's detector, fed 80 ms frames, used 1.4 %
  of one core (2026-11-22).
- **The trainer**: a Python 3.13 virtual environment with LiveKit's trainer 2.1.4 (it installs
  `livekit-wakeword-bench` 0.1.2) and PyTorch with CUDA:

  ```sh
  uv venv --python 3.13 .venv
  uv pip install --python .venv/bin/python "livekit-wakeword[train]==2.1.4" "livekit-wakeword-bench==0.1.2"
  ```

  Jarvis's own runtime stays pinned at `livekit-wakeword` 2.1.3 in `pyproject.toml`. A model trained with 2.1.4
  runs on the 2.1.3 runtime: the two score the same clips within 2.4e-7, so train with 2.1.4 and deploy to the
  pinned runtime as it is.

  The trainer's `setup` step downloads about 20 GB of noise, room and speech sources into the Hugging Face cache
  in your home folder (`~/.cache/huggingface`), and keeps generated speech under `WORK/.cache/lkwb`. Log in to
  Hugging Face (`hf auth login`) so the downloads are not rate-limited.
- **One LiveKit Cloud project per phrase.** `setup` makes about 2,850 spoken clips per phrase with LiveKit's
  speech service, and a free project's monthly credit runs out after about one phrase. Keep each project's key
  in its own file, outside the repository, mode 0600, holding only three lines:

  ```sh
  LIVEKIT_URL=wss://<project>.livekit.cloud
  LIVEKIT_API_KEY=<key>
  LIVEKIT_API_SECRET=<secret>
  ```

  Only the generated speech uses the account; detection never does.

## Train a phrase

From a folder on the training machine holding the trainer's `.venv`:

```sh
TRAINER=.venv WORK=work tools/wake_train.sh keys/project-1.env "jarvis"
```

It runs `setup --wakeword "<phrase>" --plan build --eval`, `train --type standard` and `eval --json`, and writes
`work/<name>.onnx`, `work/eval-<name>.json` and `work/train-<name>.log`. `<name>` is the trainer's own name for
the phrase: lower case, each run of other characters turned into `_` ("Yo, Jarvis!" is `yo_jarvis`). Relative
paths are taken from where you run it. Run it in the background with its PID recorded
(`nohup … > run.out 2>&1 & echo $! > train.pid`): setup takes 8 to 15 minutes, training about 13.

The key file is read as data, never run: the script refuses one that others can read or that holds anything
but the three lines, and passes the key only to `setup` and `train`. `WORK` is created private.

Two runs of the same recipe do not give identical weights: the trainer seeds its data workers partly from the
clock.

### If it stops

- **Exit codes:** 0 done, 1 a trainer step failed (see the log), 2 bad arguments or key file, 3 the credit ran
  out.
- **The credit runs out:** the trainer logs `TTS credit quota exhausted … (429 Too Many Requests)`
  (`MaxGatewayCredits`), and the script stops before training (exit 3) so no model is trained on half the clips.
  Run it again, same `WORK`, with another project's key file. Every clip is cached by its request, so only the
  missing ones are paid for. Only the current run's output is checked, so an earlier failure in the log does not
  stop the retry.
- **Setup needs no gated dataset.** Trainer 2.1.4 with bench 0.1.2 loads only sources that need no approved
  Hugging Face access (ESC-50 comes from an open mirror, and MUSAN music replaces GTZAN), so the `--ungated`
  option that 2.1.3 needed is gone. A `WORK` an old `--ungated` run marked
  (`WORK/.ungated`) holds the reduced test set it built, and the script refuses it: use a fresh `WORK`.

### Rules

- One run per GPU at a time. Queue the next phrase behind the running one (wait on its PID) rather than
  starting both.
- Several test sources (ESC-50, WHAM!, Treble10) carry non-commercial terms: keep them and their clips out of
  the repository and off the Jarvis PC; record only the scores.
- The log and eval JSON hold absolute paths, which name your account: copy only the figures into the repository.

## Benchmark before deploying

The trainer's own test set is not enough on its own: it speaks with the same speech service as the training
clips, which may favour the new model, and it holds only about an hour of other audio, so one false wake there
reads as one an hour, and none still cannot rule out about 3 an hour. Run all three checks, with the model in use
as the baseline.

1. **The trainer's test set**, per model, on its own phrase:

   ```sh
   .venv/bin/livekit-wakeword eval --wakeword "hey jarvis" --model hey_jarvis_retrained.onnx --json
   ```

   `hey_jarvis_retrained.onnx` is `work/hey_jarvis.onnx` renamed, so it is not confused with the pinned release.
2. **About 24 hours of real media** (TV and YouTube from AudioSet, music with vocals from FMA, parliament speeches
   from VoxPopuli; all test-only, built once with the trainer's `lkwb` tool): `.venv/bin/lkwb media -o media/`
   (5 minutes, 1.7 GB; step 3 reuses these files), then run the step 1 command with `--media media/` added, for
   each model. It checks the benchmark's own media figures.
3. **Voices the models never heard, and the models together as Jarvis listens**, with `tools/wake_bench.py`.
   `synth` needs Jarvis's Kokoro files and, for the Piper voice, `en_GB-alan-medium.onnx` with its `.onnx.json`
   in `<data_dir>/voices/` ([models.md](../models.md#voices)). On the Jarvis PC:

   ```sh
   uv run tools/wake_bench.py synth clips/          # every Kokoro voice and the Piper voice, about 4 minutes
   ```

   Copy `clips/`, `tools/wake_bench.py` and `<data_dir>/wake/hey_jarvis.onnx` (into `stock/`; check its digest
   with `jarvis doctor` first) to the training machine. There, with each model named once:

   ```sh
   M="stock=stock/hey_jarvis.onnx hey=hey_jarvis_retrained.onnx yo=work/yo_jarvis.onnx jarvis=work/jarvis.onnx"
   .venv/bin/python -I wake_bench.py score-clips clips/ media/ out/ $M --workers 8
   .venv/bin/python -I wake_bench.py score-media media/ out/ $M --workers 8
   .venv/bin/python -I wake_bench.py replay media/ replays/base stock=stock/hey_jarvis.onnx@0.5 --workers 8
   .venv/bin/python -I wake_bench.py replay media/ replays/yo \
     stock=stock/hey_jarvis.onnx@0.5 yo=work/yo_jarvis.onnx@0.5 --workers 8
   ```

   Run one `replay` per combination you might deploy, each with one `hey jarvis` model. ONNX Runtime takes every
   core per session unless told otherwise, and `OMP_NUM_THREADS` does not limit it: `wake_bench.py` loads each
   model with one thread, but the trainer's `eval --media` uses every core, so run it on its own, not beside
   these. Copy `out/` and `replays/` back, then on the Jarvis PC:

   ```sh
   uv run tools/wake_bench.py report out/ clips/ \
     stock=hey_jarvis:0.5 hey=hey_jarvis:0.5 yo=yo_jarvis:0.5 jarvis=jarvis:0.85 \
     --replay replays/base --replay replays/yo
   ```

   Each model is `name=phrase:threshold`; `phrase` is the wake phrase the model is scored on.

What each step does:

- `synth` says each phrase with every voice at three speeds: the wake phrases, similar-sounding phrases
  (homophones apart), and a set of Jarvis's own reply sentences in Jarvis's configured voice. The replies matter
  because the same models listen for barge-in while Jarvis speaks.
- `score-clips` scores each clip clean, quiet (−20 dB), under TV and music at 10, 5 and 0 dB SNR measured over
  the speech, with a room echo (early reflections, direct-to-reverberant ratio 0 to 10 dB) and far away. Each
  clip keeps one noise excerpt across levels. A hit counts only from the start of the speech.
- `score-media` keeps every model's score on every 80 ms of the media, with no resets.
- `replay` streams the media through the models together as Jarvis does: each at its own threshold, every model
  reset after a wake, and nothing heard for 4 s after it (`no_speech_timeout_s`, `--deaf`).
- `report` splits the media into two halves by clip and prints, each with counts and a 95 % interval:
  - thresholds picked on half A, with their false wakes an hour on half B, so a threshold is never checked on
    the audio it was picked on;
  - recall per condition, voice group and text;
  - paired differences between models on the same phrase (exact McNemar, and an interval that resamples whole
    voices);
  - the similar phrases and reply sentences that wake each model;
  - each replay's wakes an hour, overall and per source.

Results carry the sha256 of every model and of the clips; `report` refuses results that are incomplete, mixed
from different files, or partly written.

The voices are local Kokoro and Piper ones, independent of LiveKit's speech service but still synthetic speech
from two engines; the accented Kokoro voices speak from American English phonemes.

## What moved real-speaker recall

The 2026-12-03 round (trainer 2.1.4) trained the same phrases with extra data, and two sources moved recall on
real speakers:

- **More voices in the training speech.** Adding Gemini text-to-speech voices to the training speech, with
  30 % of the voices held out of training and used only for scoring, so recall is measured on voices the model
  did not hear. A model trained on one engine's voices scores well on that engine's test voices and worse
  on people.
- **Larger noise and room pools.** Extending the noise and room-impulse-response pools the training clips are
  mixed with, so each clip is heard in more rooms and under more kinds of background.

Judge any new source the same way: hold some of it out of training, and compare models at the same false-wake
rate on the benchmark below, not on the trainer's own test set. The figures are in [models.md](../models.md).

## Decide

Compare models at the same false-wake rate, not at the same threshold: two models' scores are not on the same
scale. Write the rule down before you read the results, and apply it as written:

- **Replace the pinned `hey_jarvis`** only when the retrained one, at the threshold where half A gives the same
  false-wake rate as the pinned model at 0.5, has on half B no more false wakes an hour, recall whose
  voice-resampled 95 % interval for the difference stays above −1 percentage point in every condition, and no
  more similar-phrase wakes. Otherwise keep the pinned release.
- **Keep an added phrase on** (`yo_jarvis`, `jarvis`) only when its replay adds at most 0.25 false wakes an hour
  to the baseline replay (`replays/base`), its own clean recall is at least 90 %, and no reply sentence in
  Jarvis's voice wakes it.
- **Last check, with you:** record a few wake attempts and an evening of normal desk audio (`docs/plan.md`, the
  wake test) with the intended microphone and speakers before changing the defaults. The synthetic voices and
  the media are not your room.

## Retrain on your own clips

With `audio.keep_wake_clips` on, Jarvis keeps what a retrain needs from your own microphone
([ADR 0038](../adr/0038-keep-wake-clips.md)): the wakes (`wake-*`, with how each ended) and the tries before a
wake that fell short of the score (`near-*`, `kind: "near_miss"`, the model, the peak score, the threshold and the
seconds before the wake). Say the phrase as you do in daily use for a week or two, then:

1. **Read the score distribution.** The audit log counts every try, numbers only, so no audio is needed to see
   where your real tries land against the threshold: `jq -r 'select(.event=="wake_near_miss") | "\(.model) \(.score)"' ~/.local/state/jarvis/audit.jsonl`
   (one event per 5 s at most, `skipped` says how many more). A threshold pick or a retrain target starts there.
2. **List and copy the clips**, onto the training machine's own disk, never into a repository:

   ```sh
   uv run python tools/wake_clips_export.py                    # every clip: time, kind, model, score/threshold
   uv run python tools/wake_clips_export.py --kind near_miss   # the tries that fell short
   uv run python tools/wake_clips_export.py ~/wake-retrain/clips --kind near_miss
   ```

   The copy is a folder only you can open, with each WAV and JSON file. The originals stay where Jarvis keeps them.
3. **Label by ear.** A near miss is a try that scored under the threshold, not proof it was you saying the
   phrase: a sung line, a video or a call scores the same. Keep as positives the ones where you said the phrase
   to Jarvis. A `wake` clip whose `outcome` is `no_request` or that you did not mean is a hard negative, as the
   ADR says. Tries heard in the wake clip's own audio are also in it.
4. **Train** as above, adding the labelled clips to the trainer's positives and negatives for the phrase, and
   **benchmark** the result as below, on the synthetic and media sets too: your clips are not a test set for the
   model trained on them. Keep some aside to check it at your own threshold.

Your clips are your voice and your room: keep them off the repository, off the Jarvis PC's shared folders and off
anything that uploads, and delete the copy when the run is done.

## Train on the voice library

With `audio.keep_request_audio` on, Jarvis keeps every activation, at the microphone and in PC audio, as two
recordings sharing one id ([ADR 0044](../adr/0044-voice-library.md)): `<id>.wake.wav`, about 5 s before the
keyword, the keyword and about a second after it, and `<id>.request.wav`, from the end of the keyword to the end
of what was said, with the transcript as its label. `tools/voice_library.py` pairs them by id and cuts training
sets from them, onto the training machine's own disk, never into a repository:

```sh
uv run python tools/voice_library.py                                  # counts only
uv run python tools/voice_library.py ~/wake-retrain/library           # positive/, negative/, stt/, manifest.jsonl
uv run python tools/voice_library.py ~/wake-retrain/library --asr-filter
```

- **`positive/`** holds the wake file of each microphone activation Jarvis took as yours (PC audio did not hear
  that wake too) whose request was answered or cut off, labelled with the wake phrase. The 5 s before the keyword
  are in it, so a trainer that wants the keyword alone cuts it out. `--asr-filter` runs each wake file through
  Jarvis's own speech-to-text (written to `voxtype-library.toml` in Jarvis's config folder) and drops one in which
  no wake phrase is heard. The phrases are the wake word models' names (`yo_jarvis` is "yo jarvis"); `--phrase`
  adds one.
- **`negative/`** holds the request files of the same activations, the wake left out by construction, as hard
  negatives in your own voice; one whose transcript holds a wake phrase is left out.
- **`stt/`** holds the request file of each activation, yours and PC audio's, that was answered or cut off, with
  its transcript: an evaluation set for speech to text. The label is what Jarvis heard, so correct it by ear
  before you score against it.

`manifest.jsonl` has one line per file: its set, the activation's id, file, label and the recording it came
from. Recordings kept before the library split each activation are split where their wake ended. Label by ear as
for the clips above, and keep the export as private as the clips.

## Deploy

1. Keep the files you replace: copy `<data_dir>/wake/` and `config.toml` aside first.
2. Put the model at `<data_dir>/wake/<name>.onnx` and name it in `audio.wake_words` (`jarvis wake --words`).
3. Give a model whose report threshold differs from 0.5 its own threshold under `[audio.wake_thresholds]`, as
   `jarvis = 0.85`.
4. `jarvis wake` lists each model with its threshold. `jarvis doctor` checks each file loads and notes a
   threshold for a name that is not on. Restart Jarvis, then say each phrase once and read the service log:
   each wake names the models that passed, with score and threshold.
5. **Roll back** by putting the saved files and config back and restarting Jarvis.
6. Record the figures in [models.md](../models.md) with the commands, the counts and hours, never the machine or
   account names.
