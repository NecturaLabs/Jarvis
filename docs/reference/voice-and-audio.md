# Voice and audio

The detail behind [the architecture map](../architecture.md): what each module owns and must not do, in full. If it differs from the code, the code wins; please fix this page.

## Voice pipeline

### `voice/loop.py`

**Owns.** `VoiceLoop`, which stands on a chain of layer classes, each in a module of its own and described below from `voice/base.py` up (`base`, `hearing`, `watch`, `speech`, `acknowledge`, `request`, `steer`, `serve`, `pc`, `due`, `screens`); `VoiceLoop` itself keeps `run`, the listening loop and the wake word at the microphone. Together they own the loop and its `State` (each move audited as a `voice_state` event, with the state and where the speech came from once known, never words, so the chat can show the whole process): wake, capture, transcribe, think, speak, follow-up; the PC-audio listener (a wake word heard there plays the microphone's cues, except the wake chime while every PC output is listened to; one that came alone is greeted aloud with a varied line, after which the request is taken without another wake word). While paused, a request in flight ends without an apology and says nothing more, no follow-up window opens and nothing heard in an open one is taken, and the PC-audio streams are closed and no new one is looked for until resume; after `jarvisctl hush` the request in flight carries on in silence, and a sound still being made for it (a song) is stopped (`Hooks.hushed`). A reply cut short by speaking over it, a hush or a pause is remembered and shared as only what was heard (ADR 0008). A barge-in watcher whose microphone read failed is started again at the next watch. A PC-audio stream that starts while Jarvis waits for an answer counts as PC speech. While paused, the minute timer neither returns from coding mode nor starts a model server that stopped (`_back_when_idle` in `cli/run.py`); its first check after the resume does. While an operation makes a sound, the loop listens for the wake word as it does while speaking (`Hooks.making_sound`), so the owner can speak over a song still being made. A microphone whose capture ended is reopened (state `no-mic` meanwhile); a jump of the boot clock ahead of the monotonic one is a suspend, after which the loop listens afresh and calls `after_sleep`; with `audio.listen_when_locked` off, no request is taken at the lock screen (wake word, follow-up, spoken over a reply, PC audio). A wake word said while your Voxtype dictation runs (or spoken over a reply then) is ignored with one `wake_ignored` audit event and no chime, and dictation that starts while a request is being captured drops that request without a word (the chime has already played, as it starts with the wake word; Voxtype's recording is never touched), recorded as a `wake_ignored` event with the reason `dictation started mid-request`; a running dictation or meeting, or a status that cannot be read, keeps follow-ups off. Speech ends below `audio.vad_neg_threshold`, and a request after the wake word needs 0.15 s of speech; 320 ms from before speech is detected is kept, so a soft first sound is not cut off. A request cut short by a lost microphone or speaker ends without an apology. A request that has said nothing after `audio.working_line_s` (3 s) says what it is doing, once, from its audit events (`Hooks.recorded`, `activity.spoken_working`), never over words already on their way, after a line about the model waking up, or while paused or hushed, and not for a scheduled request or one heard in PC audio. Between requests it takes the due reminders and scheduled requests (`due`, `JobStore.take_due`), holding them while you dictate or a meeting runs (a repeating job once, at its latest time; how late each is counts up to when it runs; the service's own notices, such as a model server it gave up on, are held the same way, and while a mode switch or an update holds the voice): a reminder is said after the chime, a scheduled request goes to the agent as your own request, one that came too late is only audited (`schedule_missed`), and none opens a follow-up window.

**Must not.** Decide what an operation may do (that is `policy.py`). Touch a device directly; it uses `audio/` objects.

### `speakable.py`

**Owns.** `speakable`: a reply as words a voice can say. No Markdown marks, emoji, code fences or table rules; a dash as a pause ("to" between figures or capitalised names, "minus" in a sum); a unit sign after a number as its word; a currency sign after its figure ("50 dollars"); a web address as its site; a path or file name as its name's words; and no hash or ID.

**Must not.** Change what a reply means, or call anything outside the text it is given.

### `speechproc/`

**Owns.** The speech models at work ([ADR 0069](../adr/0069-one-speech-process.md)). `engine.py` (`SpeechEngine`) speaks, hears, dictates and listens for the web's wake words; `bank.py` keeps up to 16 voices loaded for the voice service and 16 for the others, each once, and loads one again when its file changes; `turns.py` decides whose speech is made next; `dictation.py` finds the words of a recording still being made. `server.py` (`SpeechProcess`) answers with these over the socket whose messages `wire.py` reads and writes. `client.py` asks it, keeps its connections and has the voices loaded again after a restart. `backend.py` gives the web server the engine or the client by `audio.speech_process`; `remote.py` gives the voice service, songs and `jarvisctl say` a synthesizer, a noise removal and a timed Kokoro voice.

**Must not.** Log words or sound, answer another user, or decide who may ask: the web server keeps the limits per person. `wire.py`, `client.py`, `base.py`, `turns.py` and `backend.py` import no NumPy, so the web server loads none.

### `voice/constants.py`

**Owns.** The voice loop's `State`, its timings (`FRAME_S`, the least speech in a request, the pre-roll, the wake dedupe window, the resume, barge-in, early-transcript and PC-audio waits, the screen-check pauses and the working-line gaps), the lines it says on its own (the greetings, the model-waking line, the internal-error apology) and `time_asleep`, how long the PC has been suspended.

**Must not.** Hold behaviour beyond `time_asleep`, or import anything of the loop.

### `voice/parts.py`

**Owns.** What the loop is given and passes around: the protocols of its parts (the wake-word detector, the voice activity detector, what keeps PC audio for a request heard in it, the screen watches and the PC-audio source) and its records: `PcListener` (the second ear on PC audio), `Utterance` (captured speech, or why there is none), `PcRequest`, `MicWake` and `ScreenChecks`.

**Must not.** Hold behaviour: these are shapes, with no logic of the loop's own.

### `voice/capture.py`

**Owns.** `capture_utterance` (speech from the first frame the detector rates as speech until trailing silence, a no-speech timeout or the length cap; the wake word's own tail is kept only when speech follows it at once), `EarlyTranscript` (a request transcribed at its last pause while the end of speech is still waited for, used only when nothing more was said), `with_lead` (the frames a late wake word kept), `same_wake` (two wake words heard at these times are one), `why_no_request` and `keep_for_debugging` (the owner's utterance saved when `JARVIS_DEBUG_AUDIO_DIR` is set).

**Must not.** Open a microphone or a speaker, or know the loop's state: it is given frames and returns what they held.

### `voice/base.py`

**Owns.** `VoiceBase`, the bottom layer of `VoiceLoop`'s chain: its state (`state`, audited as `voice_state`), every collaborator it is wired to (the microphone, wake word, VAD, speaker, transcriber, clips, due jobs, notices, screen watches, the spoken acknowledgements and the PC-audio listener), the wake clips' bookkeeping (kept, dropped or ended with how the wake ended), the guards that ignore a wake while the owner dictates or the screen is locked, the sleep check and the PC-audio requests' reset.

**Must not.** Hear, speak or run a request: it holds the state the layers above use and the helpers they all share.

### `voice/hearing.py`

**Owns.** `VoiceHearing`: capturing a request at the microphone (`_capture_request`, with the early transcript when `audio.transcribe_early` and the speech may be a request, and the PC audio kept for the echo check), hearing one after the wake word (dropped when dictation starts or the PC sleeps meanwhile), and the follow-up window after a reply: frames until it ends, whether speech in it may still be, and is, taken as a request.

**Must not.** Speak, answer or decide what a request means: it only hears.

### `voice/watch.py`

**Owns.** `VoiceWatch`: the barge-in watcher that listens while Jarvis works or speaks, or while an operation makes a sound (`audio.barge_in`, `Hooks.making_sound`): the wake word, or with `audio.barge_in_mode = "speech"` half a second of unbroken speech, holds the speech and the work while what follows is heard (`_hold_speech`, counted, so PC audio's watcher can hold them too); words the request in flight takes steer it (`_steer_with`, `VoiceSteer`), others are answered next as a request of their own, and with nothing said the speech goes on from the sentence it cut. It keeps the words waiting for the agent and its hooks (`_take_steers`, `_steering`, `_until_heard`), answers words a request ended before taking on their own (`_answer_late_steers`), holds the locks the agent's `cancelled` hook waits on (`_hearing`, `_pc_hearing`), ends the speaking and puts the microphone back to rest.

**Must not.** Say anything itself or decide what a request means.

### `voice/speech.py`

**Owns.** `VoiceSpeech`: saying a reply (`speakable` words, queued a sentence at a time as the agent produces them, or after the request, never waiting on the agent's thread for a cue or line still playing: the speaker follows it; a sound an operation made, as a song), the lines said while the agent works (a model waking, a model still loading, a working line after `audio.working_line_s` and the later ones, from the request's audit events, never over words on their way), the greeting a wake word alone gets, hushing (`jarvisctl hush`, a stay-quiet request; it also drops the songs a chat handed over that wait, and counts the stop) and the cue hooks the agent calls.

**Must not.** Decide whether a request may be spoken at all beyond the loop's own checks, or open a microphone.

### `voice/acknowledge.py`

**Owns.** `VoiceAcknowledge`: how a wake word and a request taken are acknowledged (`audio.acknowledge`, #119). With `"spoken"` and the lines made, a wake word at the microphone, or in the follow-up window, gets a wake line in place of the chime, naming the owner unless PC audio said it too (`_start_wake_ack`), and `WakeLine.cut` makes what the microphone hears while it plays, and `LINE_TAIL_S` (0.25 s) after, silent before speech detection and transcription, while the wait for the request grows by as much and no greeting follows; a wake word in PC audio gets a line with no name (`_pc_wake_ack`). A request taken at the microphone gets a line on the waiting ladder's thread `TAKEN_LINE_S` (0.5 s) into the agent's work (`_say_taken`), only while `_still_quiet` holds, no cue plays and the model has not begun writing the answer's words (`Hooks.answering`, `_note_answering`): a quick answer is never held back for it. An answer whose words come while the line or a cue plays is made meanwhile and played once it ends (`Speaker.queue`'s `after`). Otherwise, and until the lines are made, the cues play; `"off"` keeps only the wake chime, and the wake word said over Jarvis's own speech keeps it too.

`say_progress` queues the model's research update while the agent continues to the tool call.
Playback follows any cue already playing. The update takes the place of a timed working line
and suppresses any later spoken acknowledgement for the request. [ADR 0045](../adr/0045-model-narrates-its-research.md)

**Must not.** Make a line on the wake word's path, or speak for a request heard in PC audio or a scheduled one beyond the wake line.

### `voice/acklines.py`

**Owns.** `Acknowledgements`: the spoken lines (`WAKE_LINES`, with and without the owner's name, and `TAKEN_LINES`), made with `Speaker.render` on a thread of their own (`refresh`) for the voice in use, the language it speaks and the owner's name, and made again once any of these changed; a set that could not be made is not tried again for the same voice and name, and the cues stand in. It picks a line never the same twice running and plays it on a player of its own (`Speaker.play_clip`). `WakeLine` cuts a wake line from the microphone's frames.

**Must not.** Synthesize on the caller's thread, or hold the wake word.

### `voice/request.py`

**Owns.** `VoiceRequest`: a request after the wake word (`handle_wake`, the greeting for a wake word alone, the heard cue), its transcription and hand-over to the agent with its hooks (`_think`), what PC audio did around a microphone request for the echo check (`echo_of`; a request the speakers played is answered as PC audio), the drop of a microphone copy of a PC capture (`_pc_capture_holds`, #115), the timings audited as `voice_timing` (numbers only) and the wake clip's outcome.

**Must not.** Keep the loop's queue of requests, or decide what an operation may do (that is `policy.py`).

### `voice/steer.py`

**Owns.** `VoiceSteer`: words said over the request in flight, made out while the work still waits and handed to it as a `Steer` with whose words they are (owner, 2026-12-03, ADR 0008). At the microphone they are PC audio's when PC audio held the same wake word or the speakers played them, else the owner's; the owner's steer any request, unless they bring a `pc_overlap` the request lacks, and then are a request of their own; over a request PC audio began they take it over (it is the owner's from then on, PC audio's words in it stay outside text, ADR 0042) and carry that mark into it. PC audio's steer only a request PC audio began: over the owner's the speech goes on and `steer_refused` is audited, and the microphone's copy of words PC audio's watcher hears itself is dropped. PC audio's watcher holds a reply to PC audio and steers it from named apps only (`_held_for_pc`, `_pc_steer`). What was heard of the answer goes with the words (`Steer.heard`), and the heard cue plays as for a request taken.

**Must not.** Decide what the words mean or do (the model does), or let PC audio's words reach the owner's request.

### `voice/serve.py`

**Owns.** `VoiceServe`: running one request and each one that follows it (a request spoken over Jarvis that could not steer it, or words it ended before taking, or a follow-up heard after a spoken reply with no wake word, never while the owner dictates, a meeting runs, other audio plays or PC audio held speech), apologising for a failure without ending the loop, and admitting a request only when no mode switch or update holds the voice.

**Must not.** Listen for the wake word itself, or hear PC audio.

### `voice/pc.py`

**Owns.** `VoicePc`: the PC-audio listener (`audio.listen_to_pc`) that runs beside the microphone: its streams (none open while paused), its own wake word and VAD, the request said after the wake word queued for the loop (at most `MAX_PC_REQUESTS`, dropped when Jarvis is paused or listening restarts; `_pc_capture_ended` tells a microphone request taken as PC audio when a capture still going is over), a wake word alone greeted aloud, the cues the microphone plays, the count of PC speech that could be mistaken for the owner's follow-up, and the named apps' streams that may speak over a PC reply: over a request PC audio began they hold it and steer it (`VoiceSteer`), never the owner's.

The control socket reloads the saved listening switch. The voice service attaches or releases the PC
listener and its detectors and graph watcher. The microphone and speaker continue running. Disabling
PC audio drops its recall and ends its hearing interval. A queued request from that interval is refused
even if PC audio has since been enabled again.

**Must not.** Take the owner's word from it: a request heard in PC audio is never the owner's, and the loop's own state is moved only by the loop's thread.

### `voice/due.py`

**Owns.** `VoiceDue`: the reminders and scheduled requests whose time came (`due`, `JobStore.take_due`; held while the owner dictates or a meeting runs, and for 10 s when another program holds the jobs file as one is to begin, a repeating job once at its latest time, how late each is counted up to when it runs; a stop or a pause begins no other, and leaves the rest held), a reminder said after the chime, a scheduled request handed to the agent as the owner's request, one that came too late only audited (`schedule_missed`; a request is said not to have been done, a one-off reminder to be perhaps missed, and a job of which nobody knows whether it ran, reminder or request, is said to be perhaps missed: so is one that a service before began and never ended or that its stop cut off, a request that a pause cut off, and one that the jobs file cannot tell of), and the service's own notices, held the same way, and the songs a chat window handed over (`songs`, a `SongQueue` that the control socket's `play_song` fills): each plays between requests through the loop's own `_play`, so a wake word held while it plays, `jarvisctl hush` or a pause ends it and a request is heard over it; no chime and no follow-up window follow it; a song waits while the owner dictates or a meeting runs, and is dropped once it waited a minute, when Jarvis is paused, when `jarvisctl hush` came, or when the owner spoke over Jarvis (`SongQueue.stop`, which the loop calls from `hush` and from a request heard over speech).

**Must not.** Open a follow-up window after one, or run a job that was cancelled since it came due, or read a song's file (`sing/handover.py` does).

### `voice/screens.py`

**Owns.** `VoiceScreens`: the screen watches' checks (`pc/watch.py`), made one at a time on a thread of their own only while the loop is idle (nothing said or heard, not dictating, in a meeting, locked or paused, and not within a few seconds of anything else), dropped as soon as the loop is not idle, and the lines they make, said between requests after a chime and shown by a text front end too (`announce.WATCH`).

**Must not.** Run a check while a request runs, or ask whether the screen is locked more often than every few seconds.

### `audio/speaker.py`

**Owns.** The cue sounds (`render_cue`), the `pw-play` speaker (sentences, and sounds such as a song queued among them with `queue_sound`, played whole with their silences and checked for the wake word in chunks of 2.5 s, each with the words timed in it; once the voice's rate is known, a new player is started as the sentence it is for begins to be made, so its start-up overlaps the synthesis; a sentence queued with `after` is made at once and handed to the player once `after` returns, when the cue or line it follows has ended; a line made ahead in the voice in use, `render`, played later on a player of its own like a cue, `play_clip`; `voice` changes with the voice), voice selection, and `run_audio_program`, which runs a SoulX-Singer conversion process in a process group of its own, killed with everything it started once the program ends, runs too long or its work is stopped, and reads its stderr without blocking, so no child left holding the pipe can hold Jarvis.

**Must not.** Capture audio, or score the wake word itself: a check it is given does (`own_wake`). `audio/__init__.py` holds no code: it re-exports the public names, so `jarvis.audio` stays their import path.

### `audio/base.py`

**Owns.** What the audio modules share: `RATE` (16 kHz) and `FRAME` (80 ms), `AudioError` and the errors under it, resampling (`to_16k`, `resample_pcm`) and ONNX Runtime's options for a small streaming model (`quiet_session_options`).

**Must not.** Start a program or open a device.

### `audio/graph.py`

**Owns.** PipeWire's graph: `pw_dump`, and `GraphWatch`, the graph kept by one long-lived `pw-dump --monitor`, so with no stream to record it waits for the graph to change instead of starting a `pw-dump` every 2 s, and falls back to one `pw-dump` while the follower is down, starting it again after 1 s, doubling up to 30 s; which streams the apps play and which sources capture; the `pw-record` command lines; `wpctl` and `playerctl` with the fixed arguments of `pc_volume` and `pc_media`.

**Must not.** Record audio itself.

### `audio/mic.py`

**Owns.** `Microphone`: 80 ms frames from `pw-record`; with `stall_s`, a capture that sends nothing that long counts as ended. `PausableMic` lets go of the microphone for `jarvisctl pause`: an open reader ends with `MicPausedError`, a new one waits for `resume`; `recover` starts a capture again after it ended on its own, waiting 1 s and doubling up to 30 s.

**Must not.** Decide what is heard; it hands frames on.

### `audio/apps.py`

**Owns.** `AppAudio`: each stream the apps play by its own pinned recorder, mixed; an idle stream is not recorded until it plays.

**Must not.** Decide whether what it hears is taken; `pc/hearing.py` holds the grant.

### `audio/wake.py`

**Owns.** The wake word: LiveKit's `WakeWord`, `AzureWake` talking to the helper, `FallbackWake` (Azure's model until its helper fails, then LiveKit's for good), and `OwnVoiceCheck`, which tells whether a sentence Jarvis is about to say would itself trigger the wake word.

**Must not.** Start the Azure helper any way but `azure_wake_command` (no network).

### `audio/vad.py`

**Owns.** `Vad`: Silero VAD over 32 ms chunks of a frame.

**Must not.** Decide when speech ended; `voice/` does.

### `audio/warm.py`

**Owns.** Keeping a model file in memory: `read_into_memory` (the file cache), `pin_into_memory` and `PinOnThread` (pinned), and `FileWarmer`, which reads the speech model (`model_file` says which file) on a thread of its own from the wake word on.

**Must not.** Write to a file, or read one over `MAX_WARM_BYTES`.

### `audio/cardroom.py`

**Owns.** `on_card`: whether a spoken request's Whisper run goes on the graphics card: Voxtype's GPU build is the one in use and the card's free memory holds the model, judged before each run from the model file's size. Without room the kernel moves the local model off the card and back, which takes seconds, so the run is kept off the card (`NO_CARD` in its environment) and takes about twice its usual time on the CPU. The answer also picks the window: the full one on the card, the one cut to the clip (`audio.transcribe_short_window`) on the CPU. A video's pieces are judged too, and always use the full window.

**Must not.** Run a Voxtype command, or keep a run off a card whose memory cannot be read.

### `audio/stt.py`

**Owns.** `transcribe`: `voxtype transcribe` (on the CPU with `hide_card`) with Jarvis's own settings file (`voxtype_settings`) on a WAV `write_wav` made; whether your dictation or a meeting is running (`VoxtypeWatch`, one long-lived `voxtype status --follow`, read off the voice thread); the models Voxtype has (`installed_models`); whether the Omarchy lock screen is up (`lock_state`, asked of `omarchy-shell`).

**Must not.** Edit Voxtype's config or drive its daemon. It runs only `voxtype transcribe`, with Jarvis's own settings file, and reads `voxtype status` (followed, never polled).

Whether a transcript is in none of `audio.transcribe_languages` is `foreign_language`: by its script (`foreign_script`), or for Latin letters by its words (`textlang.py`). The voice service hears such a transcript again pinned to the first language when several are configured, and drops it when it is still foreign. A pinned language is only a hint to Qwen3-ASR: with `language = "en"` it still wrote French, Portuguese and Dutch speech in those languages (checked 2026-12-03, Voxtype 1.3.0, Kokoro-made speech), while pinning French changed what it wrote, so the pin does reach the model.

### `audio/speechserver.py`

**Owns.** `SpeechServer`: the client of the whisper.cpp server at `audio.speech_server`, one per address in a process (`speech_server`). `transcribe` sends a recording, one of more than half a minute in `parts` cut at quiet moments, and returns its words, or raises `SpeechServerError`: nothing else transcribes while a server is set. A part whose connection fails or that gets a 5xx is sent once more; a stopped run gives up the wait at once. A `passing` call (live words, the wake word's ping) is tried once and left out for `PASSING_REST_S` after a failure. `wake`, called at the wake word, sends it a moment of silence so its graphics card is awake by the end of the request.

**Must not.** Follow a redirect, use a proxy from the environment, send to a Tailscale address outside Tailscale's link, or shorten Whisper's window (`audio_ctx`).

### `audio/clean.py`

**Owns.** `Cleaner`: a recording without the noise behind its speech, by MossFormer2 (`CLEANER_MODEL`) on four CPU threads. It is brought to one level and to 48 kHz, the model says how much of each frequency in each 8 ms is speech, the rest is turned down, and it goes back to its own level and the rate asked for, with the share of the original `keep` asks for. More than `WINDOW_S` is cleaned in parts that fade into each other. `for_hearing` loads it for speech to text at start (`HEARING_KEEP`), or returns None without a usable model; `cli/run.py`'s `transcribers` runs it before the speech server and Voxtype with `audio.clean_speech` ([ADR 0059](../adr/0059-clean-speech-and-clone-voices.md)). `resampled` changes a rate and keeps the whole band, which `base.resample_pcm` does not.

**Must not.** Change the samples it is given: the voice library and the own-voice check keep the recording as it was heard.

### `audio/fbank.py`

**Owns.** `fbank`: log mel bands as Kaldi computes them, without its random noise, for the models trained on them.

**Must not.** Import beyond NumPy and the standard library.

### `audio/textlang.py`

**Owns.** `other_language`: which of English, French, Spanish, Portuguese, Italian, German and Dutch a Latin-letter transcript is clearly in when it is none of the configured ones: at least two of that language's most common small words, not counting one that is also English, and not one word of a configured language. English keeps a wider list (its function words and most common verbs), so English that names a title or a place in another language stays English.

**Must not.** Hold the owner's phrases or commands; judge text when a configured Latin-letter language is one it does not know.

### `azure_wake_helper.py`

**Owns.** MIT. A separate program, run with its own Python, that feeds audio from standard input to an Azure custom keyword model and prints `wake`, with 1.5 s of silence put into the engine's stream first and after each keyword ([ADR 0010](../adr/0010-azure-keyword-wake-word.md)).

**Must not.** Be imported by Jarvis, import Jarvis, or run with a network.

### `wakeclips.py`

**Owns.** The wake clips of `audio.keep_wake_clips` (off by default, [ADR 0038](../adr/0038-keep-wake-clips.md)). `WakeClips` holds each microphone wake from `VoiceLoop._keep_clip` until the loop says how it ended (`no_request`, `cut_off` or `answered`), adding the microphone's next `AFTER_FRAMES` frames (about a second) through `TappedMic`, and then writes a WAV file and a JSON file on its own thread, `SETTLE_S` (2 s) later, so that PC audio reporting the same wake late (`_note_pc_wake`) can still drop it. The audio before the wake is `audio.Detection.frames`: what `WakeWord` scored since its last reset, 3 s at most, held only once `keep_audio` is called, which the loop does for the microphone's detector alone, and forgotten (`forget_audio`) at the end of the follow-up window, at a drain, a failed capture and around dictation. A wake dictation takes is dropped, and so is one not yet settled when the service stops; a clip holds whatever the microphone picked up, speaker sound included. The folder is `paths.wake_clips_dir()`, 0700 with files 0600 written atomically; the newest `KEPT` (200) wake clips stay, and the newest `NEAR_KEPT` (200) near-miss clips apart from them. Near misses are the owner's likely missed tries: while idle, `WakeWord._track` follows each model's score, a run of frames from `IDLE_PEAK_FLOOR` (0.15) up to its threshold is one try with its peak (nothing is followed while Jarvis speaks), every ended try is logged at debug level and passed to `WakeClips.peak`, which writes one `wake_near_miss` audit event (model, score, `skipped`) at most every `NEAR_AUDIT_S` (5 s), and `keep_audio` holds the last `PEAK_WINDOW_FRAMES` (250, 20 s) of frames and the peaks in them, dropped by `forget_audio` like the lead-in. At a wake the up to `MAX_NEAR_MISSES` (3) highest peaks from `NEAR_MISS_GAP_FRAMES` (1 s) to `NEAR_MISS_OLDEST_FRAMES` (15 s) before it, a clip's span apart, ride in `Detection.near_misses` (`audio.NearMiss`: the audio from 19 frames before the peak to 7 after) into the wake's `_Clip`, and `_save` writes each as `near-<time>.wav` and `.json` (`kind: "near_miss"`) after the wake clip, so a wake that is dropped (PC audio heard it too) or never settles takes its tries with it. `tools/wake_clips_export.py` lists and copies the clips. A write that fails is logged. The Azure model reports no score, so its wakes are not kept (LiveKit's are, once it has taken over).

**Must not.** Take audio from the PC-audio stream or keep a wake the PC wake word heard or whose request the speakers played (`echo.py`); raise into the voice loop or make it wait for the disk.

### `voicelibrary.py`

**Owns.** The voice library of `audio.keep_request_audio` (off by default, [ADR 0044](../adr/0044-voice-library.md)): each activation keyword heard, at the microphone or in PC audio, as two recordings sharing one id. With the setting on, `VoiceBase` keeps a ring of the last `LEAD_FRAMES` (75, 6 s) frames read at the microphone, in `wakeclips.TappedMic` (`_mic_ring`), and `VoicePc._heard` one of each PC stream (`_pc_ring`): references to frames already read, one append a frame, emptied at a drain, a failed capture, dictation, a pause and a stream's end, never by a wake word model's reset. The detectors report each detection's scores without holding audio (`WakeWord.note_detections`). At a microphone activation `_keep_clip` opens a `Recording` with the ring as its lead-in (`_open_recording`, kept in `_recordings` by the wake's time, at most `MAX_OPEN`); `_recorded` adds every frame the request's capture reads (`_capture_mic`, a greeting's second capture, `_hold_for_request` over held speech) to it; `_answer` labels it with the transcript and how Jarvis took it, `Hooks.session` with the session; and the activation's end keeps it (`_close_recording`: `handle_wake`, a request not admitted, one heard over held speech that brought nothing, the end of `_serve`), unless dictation took the request (`_drop_recording`). A follow-up without the keyword has none. In PC audio `_open_pc_recording` opens one at the wake, `_pc_recorded` fills it from the capture, `PcRequest.recording` carries it to `_answer`, and one no request took is kept by `_close_pc_recording`; a queued request dropped before its answer keeps its recording too (`_keep_pc_unanswered`). `VoiceLibrary.keep` returns at once: its writer, one `ThreadPoolExecutor` thread (`jarvis-voice-library`) made at the first recording, waits `SETTLE_S` (2 s), meanwhile `note_pc_wake` marks a microphone recording PC audio heard too (`heard_in_pc`), then `save` writes `<id>.wake.wav` (the lead-in and the first `AFTER_FRAMES`, about 1 s, read after the keyword), `<id>.request.wav` (what the capture read), `<id>.json` and a line in the day's `index.jsonl`, and `prune` deletes the oldest activations, their files together, past the cap. At most `MAX_PENDING` (8) wait; one more is dropped with a warning. `close` writes what is held. Folders are 0700 and must be the owner's, never a link; files 0600.

**Must not.** Write on the request path or make it wait; copy frames while idle; record a follow-up without the keyword, or a request dictation took; expire with `privacy.keep_days`.

### `echo.py`

**Owns.** Telling a microphone request that is PC audio played through the speakers (#86; no echo cancellation, [ADR 0003](../adr/0003-pc-audio-is-not-the-owner.md)). `PcEcho` keeps the last `RING_S` (10 s) of the PC-audio frames the watcher already reads, in RAM: `VoiceLoop._heard` feeds it each frame (one copy and a peak check, about 2 µs per 80 ms frame), with silence in place of a frame while Jarvis speaks with every output listened to, and notes when a frame was louder than `SOUND_PEAK` (−40 dBFS). A pause and a suspend drop it; the end of the stream drops it `RING_S` later (`end`, then `expire`, which `_listen` calls with each idle microphone frame and `keep_for` with each capture), so a request that echoes a stream's last words is still checked. When a microphone capture ends, `_capture_request` has it copy what it holds for that request (`keep_for`, two at most), which `_beside_pc` takes out for the check, before transcription (`taken_for`); `expire` drops a copy left unused once it is `RING_S` old, and `forget` drops the copies with the ring. `VoiceLoop.pc_echo` shows it. `echo_of`, a pure function, decides in two steps, both needed: GCC-PHAT over 200 to 3800 Hz finds the delay at which the PC audio lines up with the request whatever the gain and the room's delay, and its peak must stand `MIN_PEAK` (12) times over the spread of the other delays; then, at that delay, the share of the request's power in the band that a linear filter of the PC audio explains (Welch spectra over 128 ms segments, `SEGMENT`) must be at least `MIN_SHARE` (0.5). The peak alone cannot tell an echo from the owner speaking while a call plays, because the call's faint echo under the owner's voice lines up too; the share can. Below `SILENT_RMS` either side, or under 0.5 s of overlap, it finds no echo. It costs 5 ms for a 1.5 s request and 16 ms for a 15 s one against 10 s of PC audio, once per microphone request and only while PC audio is listened to.

How the thresholds were chosen, on synthetic speech-like signals (syllables of harmonics with a moving pitch, noisy ones and gaps; [`tests/test_echo.py`](../../tests/test_echo.py)), not in a real room: echoes of the last 4.5 s of PC audio, delayed, 22 to 34 dB quieter, dulled and given a 0.25 to 0.7 s reverberation up to 6 dB louder than the direct sound, with noise 10 to 20 dB below, gave a peak of 27 to 91 and a share of 0.53 to 0.89, all 40 caught. Short ones are harder: of 120 echoes of 1 to 1.5 s, 113 were caught, the misses in the noisiest rooms (peaks from 9). The owner's own speech gave peaks up to 17 in 900 requests of 1 to 3 s, and a share up to 0.59, but never both over the thresholds; with PC audio's echo under it at −3 dB the share stayed at most 0.46 (4.5 s) and 0.49 (1.5 s). At equal loudness some of the owner's requests are taken as PC audio: someone else's, so asked about, the safe way round. Spans of 64 ms explained too little of a long reverberation (8 of those 40 echoes missed); spans of 256 ms took the owner's short requests over a call for echoes.

**Must not.** Keep audio beyond the ring and the copy for one request, write it, transcribe it or hand it to the model; run anything while idle.

### `espeak.py`

**Owns.** Espeak-ng from the `piper-tts` wheel, for everything that phonemizes: `clauses` for Kokoro, and `sounds`, how a name sounds, for Spotify's name matching (kept per name). Every call holds Piper's own espeak lock.

**Must not.** Call espeak without that lock: it is not safe from two threads.

### `kokoro.py`

**Owns.** Kokoro text to speech on ONNX Runtime, phonemized by espeak-ng (`espeak.py`); with `audio.kokoro_phoneme_map`, espeak's phonemes are rewritten first (`phonemes.py`). `timed` also gives how long each phoneme symbol lasts (the model's second output), for singing. A model file loads once per process, whichever voices use it.

**Must not.** Play audio. It returns samples.

### `pockettts.py`

**Owns.** Pocket TTS (`english_2026-04`) English text to speech on ONNX Runtime at 24 kHz ([ADR 0060](../adr/0060-pockettts-local-voices.md)), with a pure-Python SentencePiece Unigram Viterbi tokenizer, cached Flow-LM KV voice prefill, mixed-precision ONNX loading and `.npz` voice archive validation (`load_voice_npz`, `save_voice_npz`).

**Must not.** Play audio or download models. It returns int16 PCM samples.

### `cloning/`

**Owns.** BlueTTS and Pocket TTS voices made from recordings of a person who agreed to it ([ADR 0059](../adr/0059-clean-speech-and-clone-voices.md), [ADR 0060](../adr/0060-pockettts-local-voices.md)). `recordings.py` finds them (folders, or the voice library's), cleans and levels them, splits pauses and keeps the one person consensus models agree on. `voice.py` is BlueV3's reference encoder; `pocket.py` is Pocket TTS's Mimi 24 kHz reference encoder and prompt selector. It reuses the voice prefill across seeds and scores the quantized prompt against the source pitch range. `judges.py` holds the models that mark sound, acoustics and likeness. `fit.py` keeps good recordings apart to judge by (`split`), finds the share of an archive that clones best (`pick`), searches for a closer voice (`fit`) gated by the independent `referee`, and scores every requested take across fixed seeds (`evaluate`). `say.py` speaks a sentence several times and keeps the closest take among those with the fewest word errors. `tools/voice_clone.py` is its only user.

**Must not.** Be imported by anything in `packages/` outside the package; put a voice in a list of voices; send a recording anywhere.

### `phonemes.py`

**Owns.** The table that rewrites espeak's English phonemes into the symbols Kokoro was trained on (from misaki).

**Must not.** Import anything but the standard library: it is a table and two small functions.

### `speechtest.py`

**Owns.** `jarvisctl speech-test`: the cards, recording a private set (WAVs and `set.jsonl`, 0700/0600) through a capture the CLI passes in, scoring it with a transcriber (word errors, names heard, time), and comparing two scores pair by pair (exact sign and McNemar tests).

**Must not.** Open the microphone or run Voxtype itself: `cli/speech.py` passes both in. Send anything anywhere.

### `levels.py`

**Owns.** The sound levels of one capture (`levels`): peak, speech level, room floor, signal-to-noise ratio, how loud its first 20 ms already were, and the share of clipped samples. `voice/request.py` logs them as one `levels:` line before each transcription, numbers only.

**Must not.** Keep or log the sound itself.

### `sentences.py`

**Owns.** Where a sentence of a reply ends (`sentence_end`, `split_sentences`), so speech starts before the reply is whole; every end is also one for `agent.claims_action`. `first_clause_end` finds the first comma, semicolon or colon, or a dash that sets off a clause (an em dash, or an en dash with space on both sides, once a word follows; never one beside a figure, which is a range), at least 24 characters in, of a first sentence still being written, which the reply stream speaks from at once unless that clause says something was done.

**Must not.** Decide what may be spoken; the agent's reply stream does.

### `replyguard.py`

**Owns.** `trimmed`: drops a stock interjection before a reply's answer and a last sentence that only offers more help or hopes it helped, never the middle of a reply, a sentence with a figure or a quote, or what would leave it empty; the agent applies it in `_final` and audits what went (`reply_trimmed`). `lead_trimmed` and `may_lead` let the reply stream hold the start of an answer until its first sentence or clause ends, then speak it without the interjection, so what was said stays the start of the final reply; `may_open_with_lead` lets a window's preview start as soon as the words can no longer become one; `is_offer` holds such a sentence back. `opener_bias` turns `OPENERS` into Strata's `logit_bias` from the served model's own `vocab.json` (none without one), which `app.strata_model` gives the model client. Its lists are of Jarvis's words, never the owner's.

**Must not.** Decide what a request means; change the middle of a reply.

### `models.py`

**Owns.** The pinned sha256 of each model file Jarvis loads, for `jarvisctl doctor`.

**Must not.** Download anything or fail a request over a digest.

## Singing

### `sing/score.py`

**Owns.** The score the model writes for `sing` (a list of notes, each an object with `syllable`, `pitch` and `beats`; a trailing `-` joins syllables, `~` holds, the pitch `rest` rests, a note without a syllable is sung on "la"; a `~` with nothing before it to hold is sung on "la" too; the tool's schema allows a note name in octaves 0 to 8 or a rest and 0.125 to 8 beats), read and checked before any sound: at most 64 notes and 30 s, a song written outside C2 to C6 moved into it by whole octaves, lengths 0.125 to 8 beats, tempo 40 to 220, Latin letters only (singing is in English: a word in another script is refused, fullwidth letters are folded to plain ones); `spelled` lays a lyric given as one text on the notes, a syllable a note (a word split at its hyphens or by its vowels); `Score.timed_words` gives the seconds each word is sung in, and `fitting` counts the notes of a song too long that fit, up to the last whole word (`sing/ops.py` sings those and tells the model to send the rest).

**Must not.** Hold a song or a phrase of its own: every song is the model's score.

### `sing/psola.py`

**Owns.** `PsolaSinger`, the speaking-voice singer: Kokoro says each phrase (with one more word after it, dropped, so the last word does not fall and creak), each word is split into syllables at its vowels, and Praat's overlap-add stretches each vowel's clearly voiced part to its notes and sets their pitch, with a glide at the end of each note and a vibrato on long ones; within a phrase a vowel starts on its note's beat and the consonants before it are sung ahead of the beat, in the end of the note before; the song is moved by whole octaves towards the voice; the source is padded so Praat's output, at most three times its input, holds the whole song. Its `Budget` is checked before each phrase is said and before each is sung.

**Must not.** Play sound. Run anything but Praat in this process.

### `sing/arpabet.py`

**Owns.** A word's ARPAbet phones, mapped from espeak's American English IPA, for SoulX-Singer.

**Must not.** Guess from the spelling.

### `sing/soulx.py`

**Owns.** `SoulxSinger`: before every song the runner bundle is checked against its pins (`verify`, `runner_problem`: every file of `models.SOULX_RUNNER` a regular file, not a link, with its size and sha256, hashed again only once it changed) and the model by its size, and a bundle that fails sings the speaking voice's song; the same song sung first by `PsolaSinger` is the reference clip; both scores are written as SoulX-Singer's metadata in a private folder under the runtime folder, `audiocpp_cli` runs once on the GPU (through `audio.run_audio_program`) and exits, and its song is read back, checked against the length its metadata asked for, and cut to the score with the edges of silence it was asked for taken off. A failure (an exit with an error, a sound file it cannot read, one with fewer samples than its header says, or a song more than 0.25 s off its length) or a run past 20 s or the request's time left sings the reference instead, as does a request with less than 5 s left, when the program is not started; a song stopped (the wake word over it, `jarvisctl hush`, a pause) is not started, or is ended at once, and its folder removed.

**Must not.** Download anything, keep a process between songs, or run on the CPU.

### `sing/budget.py`

**Owns.** `Budget`, what making one song may spend: `stopped` (cut short, hushed, paused or stopping) and the request's `time_left`, checked by each singer between its pieces of work; `SongStoppedError` and `OutOfTimeError`.

**Must not.** Hold any state of its own.

### `sing/engines.py`

**Owns.** Which singer `[sing] engine` makes (on the first song), which channel has the `sing` operation and how (`sing_ops`: the voice's own, the chat's only while the voice service runs), the singing voice's Kokoro files, and `jarvisctl doctor`'s checks and notes for them, the runner bundle checked whole (`soulx.runner_problem`).

**Must not.** Load anything before the first song.

### `sing/ops.py`

**Owns.** `SingOps`: the `sing` operation (`safe`, an action), which checks the score before it runs (`prepare`), renders it inside `Request.making_sound` with a `Budget` that stops once the request is cut short or hushed, and returns it as the result's `sound`; a song stopped before it was finished raises `OperationStoppedError`.

**Must not.** Play sound itself: the agent's `play` hook does. The voice channel's hook queues the song in the speaker; the chat's hands it to the voice service (`sing/handover.py`, the control socket's `play_song`), and `sing` is offered in the chat only while that service answers (`offered`, asked at most every 3 s), with `jarvisctl -p` and the coding apps never offered it.

### `sing/handover.py`

**Owns.** A song going from the chat to the voice service ([ADR 0018](../adr/0018-sing-a-song-the-model-writes.md), amended 2026-12-03). `write` (the chat's side) puts a song in `songs/` of the state folder (made 0700; a file named `song-<16 hex digits>.wav`, created new, never through a link, mode 0600): 16-bit mono PCM, then a `jlyr` chunk with the words and the seconds each is sung in and how many times it plays. `take` (the service's side) trusts nothing: the path must be exactly that folder and name (no `..`, no sub-folder, no link: the name is resolved and the file opened without following one), the folder this user's own and private, the file a regular file of this user with mode 0600 and no second link, at most 8 MB, a PCM WAV of one channel and 8 to 48 kHz holding a whole song (at most 35 s a pass, all passes within five minutes), its words at most 256, each at most 64 characters (the writer cuts a longer hyphen-joined word between its syllables), every character printable (no control, format, surrogate, unassigned, private-use or separator character other than an ordinary space) and its seconds within the song's own length (a quarter second over is taken, for a singer's rounding), in the form `encode` writes (a chunk claiming more bytes than the file holds, or a time past the song's end, is a refusal like any other); the file is removed whether it was taken or refused. `SongQueue` keeps the songs the service took (at most four, each waiting at most a minute from when the loop could first play it, not counting the time it played the song before) for the voice loop; a song that still waited too long is dropped with the rest, audited as `song_dropped` (how many, the seconds the first waited) and counts as a stop; it counts the stops (`jarvisctl hush`, a pause, speech over Jarvis): a request that sends its next verse with the count its last answer gave is refused it once a stop came between, so a request the owner stopped does not sing on. `sweep` removes song files left behind, at the service's start, never failing it (it logs the number it removed). `cached` asks whether the voice service runs at most every 3 s.

**Must not.** Play sound, open the control socket or take a path it was not given for this folder.

## The voice loop

`State` in `voice/` has six values. `VoiceLoop.run` reads frames on the main thread; the state
changes as one request moves through.

| From | To | When |
|---|---|---|
| `IDLE` | `CAPTURE` | The wake word is heard on the microphone (`handle_wake`). |
| `IDLE` | `TRANSCRIBE` | A request captured from PC audio is waiting (`_answer_pc`). |
| `IDLE` | `SPEAK` or `THINK` | A reminder came due (`SPEAK`, after the chime) or a scheduled request did (`THINK`, as your own request), and you are not dictating or in a meeting (`_run_due`). |
| `CAPTURE` | `IDLE` | No speech within `no_speech_timeout_s`, or your Voxtype dictation started meanwhile (the request is dropped without a word, one `wake_ignored` audit event). |
| `CAPTURE` | `TRANSCRIBE` | Trailing silence, or the length cap, ends the utterance. |
| `TRANSCRIBE` | `THINK` | The speech server or Voxtype returned text. |
| `TRANSCRIBE` | `SPEAK` | Your own speech could not be transcribed, or came back empty: Jarvis says it did not catch that. |
| `TRANSCRIBE` | `IDLE` | The text is a phantom (a say-nothing hallucination), or PC audio failed or came back empty. |
| `THINK` | `SPEAK` | A waiting line while the model loads (then back to `THINK`), or the final reply. |
| `THINK` | `THINK` | With `audio.barge_in`, a wake word holds the work (`_hold_for_request`, `Speaker.hold`) and the words after it steer the request in flight (`VoiceSteer`); words it may not take (PC audio over the owner's request) let it go on, and words with a mark it lacks end it and start the next (`CAPTURE`). |
| `THINK` | `THINK` | The wake word with no request after it (nothing within `RESUME_AFTER_S`, or too little speech): the hold ends (`Speaker.resume`) and the request goes on; a later wake can hold it again. |
| `SPEAK` | `IDLE` | The reply was spoken, or the request failed after an apology (`_serve`). |
| `SPEAK` | `FOLLOW_UP` | The reply to your own voice was spoken and `audio.follow_up_s` is above 0, and Voxtype is not dictating or in a meeting (or its status cannot be read). |
| `FOLLOW_UP` | `TRANSCRIBE` | Speech in the window: a request without the wake word. Unclear speech is dropped silently (`TRANSCRIBE` to `IDLE`). |
| `FOLLOW_UP` | `CAPTURE` | The wake word in the window: a request as usual. |
| `FOLLOW_UP` | `IDLE` | No speech in the window, Jarvis is stopping or paused (nothing heard in the window is taken once paused), or Voxtype started dictating meanwhile. Speech shorter than 0.3 s is dropped untranscribed and the window listens on for the rest of its time. |

Notes. There is no separate wake state: wake detection runs on the mic frames in `IDLE`. With
`audio.barge_in`, the `jarvis-barge-in` thread reads the mic while Jarvis works or speaks; with
`audio.barge_in_mode = "speech"` half a second of speech over Jarvis's voice holds it as the wake word
does (`_held_on_speech`), unless another program plays audio, and that speech starts the request.
It uses the ordinary wake score during work and `audio.barge_in_threshold` during playback.
While Jarvis works or speaks, the watcher holds the speaker
(`Speaker.hold`) and hears the request itself, holding `_hearing` so the agent waits at its next step
(`_cancelled_once_heard`). Words the request takes steer it and the speech not heard yet is dropped; a request of their own is kept for `_serve` (`_barged_request`) and the speech is hushed.
Without one within `RESUME_AFTER_S` (2 s), the speech resumes from the cut sentence (`Speaker.resume`)
and the work goes on. At the microphone, a wake word followed by `audio.wake_greeting_s` of silence is
greeted aloud (`GREETINGS`, never the same line twice running), then the request is heard without
another wake word. With `audio.acknowledge = "spoken"` (the default) and the lines made, a wake line
takes the chime's and the greeting's place and a short line the heard cue's (`voice/acknowledge.py`).
Otherwise a request said at the microphone or heard in PC audio is acknowledged with a soft
falling chime as soon as it is taken, before it is transcribed. A wake word that
ends with no request gets one low note. A request that fails gets the `failed` cue, a lower falling pair, just before the apology (both off with `audio.acknowledge = "off"`; `VoiceSpeech._play_failed`): on the agent's `model_error` event (`_work_event`), on any other failure of the request (`_serve`), and when transcription fails for a request said at the microphone with no follow-up window open; never for a request heard in PC audio, a scheduled one, or one cut short by a lost microphone or speaker. A wake word heard in PC audio while Jarvis is idle plays the
wake chime, as at the microphone. PC audio's wake chime and low note play only where the microphone's
wake word would be taken (not while paused, dictating, at the lock screen or during an update), and
not while every PC output is listened to (`pc_audio_apps = []`), where the cue would be captured. The cues (`listening`, `heard`, `dropped`, `failed`, `thinking`) are rendered once, at `audio.cue_level`. Each spoken
request records a `voice_timing` audit event of numbers only (capture, transcription, first words,
first audio, agent and total seconds, and the wake-to-chime milliseconds); first audio is the first
line played, a progress line included, and first words the answer's own. It also holds the request's
audio seconds (`audio_s`), the Voxtype runs made for it, stopped early ones included (`stt_runs`), whether
the speech model's file was in memory as the capture ended (`model_cached`), whether the model read the
request's start ahead at the wake word (`primed`, #91) and the tokens the first model call read anew
(`first_read_tokens`). `stt_early` says the
transcript was made early: with `audio.transcribe_early`, `capture_utterance` tells `EarlyTranscript` of each
0.3 s pause in a request, `EarlyTranscript` transcribes the speech so far on a thread (one at a time), and the
request uses that transcript only when it ended on the silence of that same pause. A run whose speech
went on is stopped as the speech resumes (`on_resume`; `StopRun` kills its `voxtype transcribe` process
group, Voxtype's model worker with it), so the next pause, or the request's own transcription, never
waits for it (#91); otherwise the request is transcribed as before, so it has one transcript. The
follow-up window starts none for speech it would drop. At the microphone's wake word the prewarm
thread then has the model read the request's start ahead (`prime`, `Agent.prime_conversation`).
The agent records and shares the reply once playback settles. An interruption records the sentences
that had started playing and marks the turn as stopped.
The loop's state stays as it was while the watcher listens.
The watcher reads the microphone from one frame after the work starts (`_watch_work`) until
`_end_speaking` sets its `done` event and joins it; the loop reads the microphone only outside that
span, so no frame is read by two threads (`CheckingMic` in `tests/test_voice.py` fails on a concurrent read).
The voice service owns `PcAudioAuthority`, the grant the owner can enable by microphone
([ADR 0031](../adr/0031-pc-audio-authority.md)). The grant is saved privately for the
configured sources and only applies to requests heard after it started. The request keeps its
PC-audio origin.

A stretch of speech that ends without an interruption logs the closest score heard from
`NEAR_MISS` (0.2) up. A request the agent answers with no words, or one where the owner asked for quiet
(`stay_quiet`, which the agent passes on through `Hooks.quiet` even when words were heard first; it also hushes what was queued, unless a song was queued in the request, which then plays in full), opens no
follow-up window. A sentence the speaker found wake-like (`Speaker.interruptible`) is not spoken over
while it plays and for `GUARD_TAIL_S` (1 s) after. After
speech that was not interrupted, `_end_speaking` drains the capture so Jarvis cannot hear itself. A
waiting line spoken through `_cue` moves the loop to `SPEAK` and back to `THINK`. After
`audio.working_line_s` with nothing said, the ladder can queue a working line while the loop stays
in `THINK`, and up to two more `PROGRESS_AGAIN_S` apart (a repeat says the work goes on instead). An
operation marked `slow` is named as it starts (the agent's `started_slow` hook, once a step and not
in a step the model's own line told), which puts the next line back. The model's own line
(`say_progress`) takes a fixed line's place. They are skipped after a waiting line or a request for silence. With spoken
acknowledgements the same thread says the line for a request taken, once, at `TAKEN_LINE_S` (0.5 s),
when nothing was said and nothing plays (`VoiceAcknowledge._say_taken`).
With `audio.thinking_sound` (off by default) the same ladder thread also plays the `thinking` cue, a soft note, from `THINKING_FIRST_S` (1 s) and each `THINKING_EVERY_S` (2.5 s) after, but only while `_still_quiet` holds: no words on their way, no waiting line, not hushed or paused and nothing playing, so it waits while a working line plays and goes on after it. It waits on the ladder's event between notes, so an idle loop runs nothing for it, and its thread ends with the request. It is not played for PC-audio or scheduled requests, nor while every PC output is listened to.
Every capture has a timeout, and a failed request ends in `IDLE`.

## One request, from wake word to spoken reply

1. `audio/`: `Microphone` streams 80 ms frames from `pw-record`. `WakeWord` scores each frame (or
   `AzureWake` passes it to the Azure helper, with `audio.wake_engine = "azure"`).
2. `voice/`: `handle_wake` calls `capture_utterance` (Silero `Vad` finds the end of speech) and
   `_reply` runs `audio.transcribe` (`voxtype transcribe`). Speech from the mic is tagged
   `Origin.OWNER_SPEECH`; speech captured from PC audio is tagged `Origin.PC_AUDIO`, and the same
   request heard on both is counted as PC audio: a wake word both heard within `WAKE_DEDUPE_S` (2 s), or
   a microphone request `echo.echo_of` finds in the last 10 s of PC audio (`_beside_pc`, #86).
   One utterance both heard is answered once (#115): a microphone request so taken is dropped,
   before the agent, when a queued PC capture holds it (`_pc_capture_holds`), and the capture is
   answered, whole, as PC audio. A capture still going is waited for, `PC_LINK_WAIT_S` (3 s) at
   most. The link needs both signals: the two spans (wake time to wake time plus the samples'
   length) overlap, and `echo_of` finds the request in the capture's own samples; never their
   words. With either unsure, or the check failing, both are answered. The drop is audited as
   `pc_duplicate_dropped` (`overlap_s`, `peak`, `share`, `lag_s`, numbers only) and logged at info.
   `_beside_pc` also notes whether PC audio played, held the wake word or was being taken within
   `echo.OVERLAP_S` (10 s) before a microphone request (`Hooks.pc_overlap`). With PC audio not
   listened to, or muted at any time since then, no check runs and the request is the owner's, unmarked
   ([ADR 0056](../adr/0056-no-refusal-without-an-echo-check.md)). **Provenance is first attached here.**
3. `agent/`, `Agent.handle`: records a `request` audit event. With PC audio listened to, a
   microphone request's event also holds `pc_overlap`, `pc_wake_gap_s` (seconds from PC audio's last
   wake word to this request's, null for none) and `pc_echo`: `echo`, `none`, or `not_run` when the
   check failed and the request was kept as heard, with `pc_overlap` set since nothing cleared it.
   A request during which PC audio was muted holds only `pc_echo: muted`.
   `pc_overlap` also reaches the request's operations (`Request.pc_overlap`). A request that is not the
   owner's is wrapped as someone else's words and kept out of the history. While Jarvis asks
   first, a chat paste over 200 characters is wrapped as `<data origin="paste">` and marks the
   request as untrusted.
4. `shortcuts.match`: a plain command said to Jarvis (`Hooks.commands`, set by the voice channel; typed
   words never match) skips the model and becomes a tool call, answered with the
   operation's ready sentence (`Result.spoken`) or, in a window that shows the reply, its Markdown
   layout (`Result.written`) when it has one. Anything else goes to
   `StrataModel.chat` with the system prompt, the remembered conversation (its newest turns that fit,
   when it is over its budget; it is summarized after the reply, not inside the request) and the tool
   schemas. Before that call `Agent._recall` looks the owner's own words up in long-term memory
   (`longterm/`, [ADR 0040](../adr/0040-long-term-memory.md)) and adds the few memories that bear on
   them after the request, as data, for that request only; never for a request heard in PC audio, a
   scheduled one or one Jarvis began itself.
5. Each call goes through `Agent._run_calls` (`_screened`, `_guarded`, `_admitted`, `_decided`, then `CallGate.attempt`):
   - `operations.validate_args` checks it against the operation's schema; an unknown name or bad
     argument is refused and audited. An amount past either end of its range (`Operation.clamped`:
     a volume, a skip count, a timer's minutes) is brought to that end instead: a volume of 200 is
     set to 100, and the audit log records it (`tool_clamped`, what was asked and what was used). A
     number that picks something (an id, a PID) is never clamped.
   - **The policy decides** here: `policy.decide` returns run or deny from the operation's class (the
     owner's override, else `safe`); nothing asks before an action ([ADR 0041](../adr/0041-nothing-asks-before-an-action.md)).
     A request heard in PC audio without the owner's grant may make no side effect (`tool_denied`), and
     a serious call (`Operation.serious`) is refused when the request was heard in PC audio, came while
     PC audio played (`Request.pc_overlap`, #86) or was scheduled (`tool_rejected`).
   - Only when the call is not refused, `Operation.prepare` may bind "whatever is current" to a
     concrete target (`spotify_play`, `spotify_change_volume` and `spotify_like`; `write_file`
     binds the resolved path, the folders it would make and a replaced file's size and identity),
     or refuse it (`stop_process` refuses a PID `find_processes` did not list in this request, and
     any request heard in PC audio: `Agent.handle` runs each request in its own `request_scope`).
   - **The cap on actions**: a side effect the policy lets through is refused when
     `ratelimit.ActionRate` has no room (`full`, which counts nothing); it takes its place (`take`)
     only once it may run, right before `op.run` (`CallGate.run_counted`), so a refused action takes
     none. Past `boundaries.max_actions` in the window it is refused,
     audited as `action_limit`, and the owner hears why.
   - **The call is bound to one exact action**: `action_hash` of the operation and its final
     arguments is computed after `prepare`, and is the digest the call runs and is audited under.
   - **The audit entry is written**: `tool_call` (with the verdict and digest, and an operation's
     `hashed` arguments, such as a write's content, as a SHA-256 and a length) before the call runs,
     then `tool_result`, `tool_failed`, or `tool_stopped` for an operation stopped part way (a song
     still being made when the owner spoke over Jarvis or hushed it). The first and last events of a
     request are `request` and `reply`.
6. A tool result keeps its origin. Text from outside (Spotify names) is wrapped as
   `<data origin="...">` for the model and marks the rest of the request as untrusted. Jarvis's own
   status text stays trusted.
7. The reply is streamed (`StrataModel.chat` with `on_delta`): `agent._ReplyStream` passes each
   finished sentence (`sentences.sentence_end`) of the message's text, or of a first `no_action`
   call's `reply`, to `Hooks.speak` while the model writes on; before anything is said, a long first
   sentence goes from its first clause (`sentences.first_clause_end`). `Hooks.answering` is told once
   as the answer's words begin, so the voice skips its line for a request taken. It holds a sentence claiming an
   action before any succeeded, and stops once a tool call follows: sentences of the text already
   passed on play out, unless one claims an action; then, as for a `no_action` reply that is not the
   answer, the speaker is hushed (what is playing ends, the rest is dropped).
   `Agent._final` checks the whole reply that claims an action when no action succeeded (a tool
   that only looks something up, `side_effect=False`, does not count; one that acted but did not
   end cleanly, `Result.acted`, does); it challenges the model once, then speaks a plain "I didn't
   manage that". `Agent._deliver` speaks
   what was not streamed yet. `speakable.speakable` turns each part into plain words and
   `audio.Speaker` synthesizes each sentence while the one before plays, through one `pw-play`,
   started while the first sentence is made.
