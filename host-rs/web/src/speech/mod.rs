//! What the page and the computers have the speech models do. The models are in a process of their own
//! (`jarvis_speech`, ADR 0069). Here is what is an account's: its voice, its places, its recordings, and
//! the words for what goes wrong.
//!
//! Who asks gets a talk (`Talk`) and hears first that it is ready, or the status and the words of a
//! refusal. When it leaves, the work is stopped. An account's place is free again once the work has
//! ended, so that nobody can have more of it going than places.

pub mod kept;
mod places;
mod sound;

use std::{
    collections::HashMap,
    path::{Path, PathBuf},
    sync::{
        Arc, Mutex, PoisonError,
        atomic::{AtomicU64, Ordering},
    },
    time::Duration,
};

use base64::{Engine as _, engine::general_purpose::STANDARD};
use bytes::Bytes;
use http::StatusCode;
use jarvis_contracts::{Json, LIMITS, TEXTS};
use jarvis_program::{
    log::{Event, Level, Outcome},
    pyjson,
};
use jarvis_records::is_session;
use jarvis_settings::voices::{Engine, Voice, find};
use jarvis_speech::{Client, Failed, Listening, Reading, Request, Sentence, Talk, heard};
use serde::Deserialize;
use serde_json::{Value, json};
use tokio::{
    sync::mpsc,
    task::spawn_blocking,
    time::{Instant, timeout},
};

use crate::{
    api::settings_in,
    link::{Link, Question},
    store::{hex, sha256},
};
use places::{Kind, Place, Places};

const VOICE: Json = TEXTS.at("voice");
const GATEWAY: Json = TEXTS.at("gateway");
/// How long a recording may take to be read by who asked for it.
const SENDING: Duration = seconds(LIMITS.at("speech").at("sending_s"));
/// How long a reply that is spoken while it is written is waited for.
const STREAMED: Duration = seconds(LIMITS.at("speech").at("streamed_s"));
/// How long work may go on that nobody waits for, before it counts as left behind.
const LEFT: Duration = Duration::from_secs(30);
/// Bytes of a text to read aloud, far past what a model writes.
const LARGEST_REPLY: usize = 16 * 1024 * 1024;
/// Between two sentences of a recording, in seconds.
const PAUSE: f64 = 0.12;
const SAMPLE: &str = VOICE.at("sample").words();
/// Samples of voices that are kept.
const MOST_SAMPLES: usize = 8;
const USUAL: &str = "kokoro:af_heart";
const WAV: &str = "audio/wav";
const OPUS: &str = "audio/ogg; codecs=opus";
/// Bytes of a sound that are sent as text together: in threes, so that only the last has an end.
const ENCODED_AT_ONCE: usize = 3 << 14;
/// The model with which a client finds speech by itself, and the digest of its release.
const FINDER: &str = "vad/silero_vad.onnx";
const DIGEST: &str = LIMITS.at("speech_detector").at("sha256").words();

const fn seconds(limit: Json) -> Duration {
    Duration::from_secs(limit.whole() as u64)
}

/// What the Python server says of the speech of this PC, all from the user's settings.
#[derive(Deserialize)]
pub struct Told {
    socket: PathBuf,
    /// The folder with the models.
    models: PathBuf,
    /// The section `[audio]`, with every default.
    audio: Value,
}

pub struct Speech {
    client: Arc<Client>,
    models: PathBuf,
    audio: Value,
    /// The folder with one of its own for each account.
    profiles: PathBuf,
    /// Who knows of a reply that is spoken while it is written.
    link: Arc<Link>,
    places: Places,
    samples: Mutex<HashMap<String, Bytes>>,
}

/// For whom something is done, and in which request.
#[derive(Clone)]
pub struct Asker {
    pub request: String,
    pub account: String,
}

pub enum Ask {
    /// A text spoken in the voice the account chose.
    Speak { text: String, opus: bool },
    /// The words of a recording, which comes over the talk and is kept until its request is sent.
    Hear,
    /// A few words in one of the owner's own voices.
    Sample { voice: String },
    /// A saved reply read aloud, whose text comes over the talk.
    Reply {
        /// The transcript of its chat, beside which the recording is kept.
        session: String,
        /// It comes as the page's events, and not as one recording.
        streams: bool,
        opus: bool,
    },
    /// The one dictation of an account.
    Dictation {
        /// It is over when its speaker stops.
        ends_by_itself: bool,
        /// The recording is kept until its request is sent.
        keeps: bool,
    },
    /// What listens for the wake word for an account.
    WakeEar,
}

impl Ask {
    /// What is said where there is no speech.
    fn none(&self) -> Json {
        match self {
            Self::Speak { .. } => GATEWAY.at("no_voice"),
            Self::Hear => VOICE.at("none"),
            Self::Sample { .. } => VOICE.at("no_samples"),
            Self::Reply { .. } => VOICE.at("no_reply"),
            Self::Dictation { .. } | Self::WakeEar => GATEWAY.at("no_speech"),
        }
    }
}

/// What is said to a request that cannot be done.
struct Refusal(StatusCode, Json);

impl Refusal {
    fn told(&self) -> Value {
        json!({"status": self.0.as_u16(), "why": self.1.words()})
    }
}

/// Has `speech` do it, for as long as the talk is kept.
pub fn talk(speech: Option<&Arc<Speech>>, asker: Asker, ask: Ask) -> anyhow::Result<Talk> {
    let (ours, mut line) = Talk::pair()?;
    let speech = speech.cloned();
    tokio::spawn(async move {
        let Some(speech) = speech else {
            let none = Refusal(StatusCode::NOT_FOUND, ask.none());
            let _ = line.say(none.told(), &[]).await;
            return;
        };
        let mut work = Work {
            profile: speech.profiles.join(&asker.account),
            speech,
            asker,
            line,
        };
        // An error is that nobody listens any more.
        let _ = match ask {
            Ask::Speak { text, opus } => work.speak(&text, opus).await,
            Ask::Hear => work.hear().await,
            Ask::Sample { voice } => work.sample(&voice).await,
            Ask::Reply {
                session,
                streams,
                opus,
            } => work.reply(&session, streams, opus).await,
            Ask::Dictation {
                ends_by_itself,
                keeps,
            } => work.dictation(ends_by_itself, keeps).await,
            Ask::WakeEar => work.wait_for_its_name().await,
        };
    });
    Ok(ours)
}

/// The voices with which the page can speak. The others only the voice service has.
fn of_web(name: &str, audio: &Value) -> Option<Voice> {
    // Without the owner's RVC voices, which would be found by their plain name.
    let those = json!({"bluetts": audio["bluetts"], "pockettts": audio["pockettts"]});
    if name.is_empty() {
        return None;
    }
    find(name, &those)
}

/// The voice that makes the speech of `audio`: of an RVC voice the one it is made from.
fn synthesized(audio: &Value) -> &str {
    let voice = audio["voice"].as_str().unwrap_or_default();
    let base = voice
        .strip_prefix(Engine::Rvc.prefix())
        .and_then(|id| audio["rvc"]["voices"][id]["base"].as_str());
    base.unwrap_or(voice)
}

/// The voice an account chose and the one for other languages, else the owner's.
fn voices_of(profile: &Path, audio: &Value) -> (String, String) {
    let own = settings_in(profile).unwrap_or_default();
    let own = own.get("audio").unwrap_or(&Value::Null);
    let voice = of_web(synthesized(own), audio).or_else(|| of_web(synthesized(audio), audio));
    let fallback = |audio: &Value| {
        let name = audio["fallback_voice"].as_str().unwrap_or_default();
        name.to_owned()
    };
    let fallback = match fallback(own) {
        none if none.is_empty() => fallback(audio),
        own => own,
    };
    let fallback = of_web(&fallback, audio);
    (
        voice.map_or_else(|| USUAL.to_owned(), |voice| voice.setting()),
        fallback.map(|voice| voice.setting()).unwrap_or_default(),
    )
}

impl Speech {
    pub fn new(told: Told, profiles: PathBuf, link: Arc<Link>) -> Arc<Self> {
        let Told {
            socket,
            models,
            audio,
        } = told;
        Arc::new(Self {
            client: Client::new(socket, "web", &models, &audio),
            models,
            audio,
            profiles,
            link,
            places: Places::default(),
            samples: Mutex::default(),
        })
    }

    /// Has the voices loaded that replies are spoken with, so that the first has no delay.
    pub async fn keep_ready(self: Arc<Self>) {
        let voices = self.usual_voices();
        if !voices.is_empty() {
            Arc::clone(&self.client).keep(voices).await;
        }
    }

    fn usual_voices(&self) -> Vec<String> {
        let fallback = self.audio["fallback_voice"].as_str().unwrap_or_default();
        let named = [synthesized(&self.audio), fallback];
        let mut voices: Vec<_> = named
            .into_iter()
            .filter_map(|name| Some(of_web(name, &self.audio)?.setting()))
            .collect();
        let stock = jarvis_settings::voices::of_engines(&Value::Null);
        let bluetts = stock.first().map(Voice::setting);
        for usual in [Some(USUAL.to_owned()), bluetts].into_iter().flatten() {
            let engine = usual.split(':').next().unwrap_or_default();
            if !voices.iter().any(|voice| voice.starts_with(engine)) {
                voices.push(usual);
            }
        }
        voices.retain(|voice| {
            let engine = voice.split(':').next().unwrap_or_default();
            self.models.join("voices").join(engine).is_dir()
        });
        voices
    }

    /// The files of the wake words, which nobody is given.
    fn wakes(&self) -> impl Iterator<Item = &str> {
        let words = self.audio["wake_words"].as_array().into_iter().flatten();
        words.filter_map(Value::as_str).filter(|word| {
            let file = self.models.join("wake").join(format!("{word}.onnx"));
            file.is_file()
        })
    }

    /// Whether a wake word can be listened for here.
    pub fn can_wake(&self) -> bool {
        self.wakes().next().is_some()
    }

    /// Whether a wake word can be listened for, and how the client finds speech.
    pub fn wake_info(&self) -> Value {
        let phrases: Vec<_> = self.wakes().map(|word| word.replace('_', " ")).collect();
        json!({
            "available": !phrases.is_empty(),
            "phrases": phrases,
            "vad": crate::api::finds_speech(),
        })
    }

    /// Whether a voice is there to speak with. Its process may be down for a moment.
    pub fn has_voice(&self) -> bool {
        let voices = self.models.join("voices");
        let engines = [Engine::Kokoro, Engine::BlueTts, Engine::PocketTts];
        let folder = |engine: Engine| engine.prefix().trim_end_matches(':');
        engines
            .into_iter()
            .any(|engine| voices.join(folder(engine)).is_dir())
    }

    /// Whether replies can be spoken now.
    pub async fn can_speak(&self) -> bool {
        self.has_voice() && self.client.is_there().await
    }

    /// Whether speech becomes text now.
    pub async fn hears(&self) -> bool {
        self.client.hears().await
    }

    /// How names sound, for those that were heard and not read.
    pub async fn sounds(&self, names: &[String]) -> Vec<Option<String>> {
        self.client.sounds(names).await
    }

    /// The public model that finds speech and its digest, when it is the one of its release.
    pub fn finder(&self) -> Option<(Vec<u8>, String)> {
        released(&self.models.join(FINDER), DIGEST)
    }

    /// What is said of a recording that got no words. The speech server, when there is one, alone turns
    /// speech into text: none means that it is unavailable.
    fn not_heard(&self) -> Refusal {
        match self.audio["speech_server"].as_str() {
            None | Some("") => Refusal(StatusCode::UNPROCESSABLE_ENTITY, VOICE.at("unheard")),
            Some(_) => Refusal(StatusCode::SERVICE_UNAVAILABLE, VOICE.at("no_samples")),
        }
    }
}

/// A file and its digest, when that is the `digest` of its release.
fn released(file: &Path, digest: &str) -> Option<(Vec<u8>, String)> {
    let data = std::fs::read(file).ok()?;
    let own = hex(&sha256(&data));
    (own == digest).then_some((data, own))
}

/// Nobody waits for it any more.
struct Gone;

impl From<anyhow::Error> for Gone {
    fn from(_: anyhow::Error) -> Self {
        Self
    }
}

type Done<T = ()> = Result<T, Gone>;

/// One thing that is done for an account.
struct Work {
    speech: Arc<Speech>,
    asker: Asker,
    /// The account's folder.
    profile: PathBuf,
    /// To who asked.
    line: Talk,
}

/// What `work` comes to, unless whoever asked leaves first. That one says nothing meanwhile.
async fn waited<T>(line: &mut Talk, work: impl Future<Output = T>) -> Done<T> {
    tokio::select! {
        biased;
        done = work => Ok(done),
        _ = line.answer() => Err(Gone),
    }
}

/// All that whoever asked sends, until it says that this is all.
async fn whole(line: &mut Talk, most: usize) -> Done<Vec<u8>> {
    let mut whole = Vec::new();
    loop {
        let (about, piece) = line.answer().await?;
        whole.extend_from_slice(&piece);
        if whole.len() > most {
            return Err(Gone);
        }
        if about.get("end") == Some(&true.into()) {
            return Ok(whole);
        }
    }
}

/// How long something took, for its line in the log.
struct Timed(&'static str, Instant);

impl Work {
    async fn say(&mut self, about: Value, sound: &[u8]) -> Done {
        match timeout(SENDING, self.line.say(about, sound)).await {
            Ok(Ok(())) => Ok(()),
            _ => Err(Gone),
        }
    }

    async fn refuse(&mut self, refusal: &Refusal) -> Done {
        self.say(refusal.told(), &[]).await
    }

    /// Sends something whole after what it is.
    async fn give(&mut self, about: Value, data: &[u8]) -> Done {
        self.say(about, &[]).await?;
        for piece in data.chunks(jarvis_speech::PIECE) {
            self.say(json!({}), piece).await?;
        }
        Ok(())
    }

    async fn recording(&mut self, wav: Bytes, wants_opus: bool) -> Done {
        let packed = match wants_opus {
            true => sound::opus(&wav).await,
            false => None,
        };
        let (data, kind, name) = match packed {
            Some(opus) => (opus.into(), OPUS, "reply.ogg"),
            None => (wav, WAV, "reply.wav"),
        };
        let about = json!({"kind": kind, "name": name, "size": data.len()});
        self.give(about, &data).await
    }

    fn began(what: &'static str) -> Timed {
        Timed(what, Instant::now())
    }

    fn ended<T>(&self, timed: &Timed, said: Option<u64>, done: &Result<T, Failed>) {
        let Timed(what, began) = timed;
        let line = Event::new(
            Level::Info,
            "web.speech.ended",
            "Speech was turned into words, or a text into speech",
        )
        .request(&self.asker.request)
        .code("account", &self.asker.account)
        .code("what", what)
        .took(began.elapsed());
        let line = match said {
            Some(said) => line.count("chars", said),
            None => line,
        };
        match done {
            Ok(_) => line.outcome(Outcome::Ok).write(),
            Err(why) => line.outcome(Outcome::Failed).error(why).write(),
        }
    }

    /// Has work stop that nobody waits for, and gives its place back once it has.
    async fn stopped(&self, request: &mut Request, place: Place) {
        let stops = async { while !request.stop(LEFT).await {} };
        self.left(stops, place).await;
    }

    /// Gives the place of work back that nobody waits for, once it `ends`.
    async fn left(&self, ends: impl Future<Output = ()>, place: Place) {
        tokio::pin!(ends);
        if timeout(LEFT, &mut ends).await.is_ok() {
            return;
        }
        Event::new(
            Level::Error,
            "web.speech.left",
            "A speech model did not stop: its work was left behind",
        )
        .request(&self.asker.request)
        .code("account", &self.asker.account)
        .outcome(Outcome::Stopped)
        .write();
        // Until it ends, the account can begin no other of the same kind.
        place.leave();
        ends.await;
    }

    /// What `opens`, for which the models may have to be loaded, or why it does not. It cannot be
    /// stopped before.
    async fn opened<T: AsMut<Request>>(
        &mut self,
        opens: impl Future<Output = Result<T, Failed>>,
        place: Place,
    ) -> Done<(Result<T, Failed>, Place)> {
        tokio::pin!(opens);
        if let Ok(opened) = waited(&mut self.line, &mut opens).await {
            return Ok((opened, place));
        }
        let ends = async {
            if let Ok(mut opened) = opens.await {
                while !opened.as_mut().stop(LEFT).await {}
            }
        };
        self.left(ends, place).await;
        Err(Gone)
    }

    async fn voices(&self) -> (String, String) {
        let (profile, speech) = (self.profile.clone(), Arc::clone(&self.speech));
        let voices = spawn_blocking(move || voices_of(&profile, &speech.audio)).await;
        voices.unwrap_or_else(|_| (USUAL.to_owned(), String::new()))
    }

    /// A text spoken as one recording.
    async fn spoken(
        &mut self,
        text: &str,
        voice: &str,
        fallback: &str,
        place: Place,
    ) -> Done<Result<(Bytes, Place), Failed>> {
        let timed = Self::began("speak");
        let mut reading = None;
        let speaks = async {
            let reading =
                reading.insert(self.speech.client.read(text, voice, fallback, true).await?);
            let sentence = reading.next().await?.ok_or(Failed::Nothing)?;
            reading.next().await?; // its end
            Ok(sentence)
        };
        let Ok(spoken) = waited(&mut self.line, speaks).await else {
            if let Some(mut reading) = reading {
                self.stopped(&mut reading.request, place).await;
            }
            return Err(Gone);
        };
        let said = spoken.as_ref().map_or(0, |spoken: &Sentence| spoken.said);
        self.ended(&timed, Some(said), &spoken);
        Ok(spoken.map(|spoken| (sound::wav(&spoken.pcm, spoken.rate).into(), place)))
    }

    async fn speak(&mut self, text: &str, opus: bool) -> Done {
        if !self.speech.has_voice() {
            let none = Refusal(StatusCode::NOT_FOUND, GATEWAY.at("no_voice"));
            return self.refuse(&none).await;
        }
        let Some(place) = self.speech.places.take(Kind::Speak, &self.asker.account) else {
            let busy = Refusal(StatusCode::TOO_MANY_REQUESTS, GATEWAY.at("speaking"));
            return self.refuse(&busy).await;
        };
        let (voice, fallback) = self.voices().await;
        let Ok((wav, _place)) = self.spoken(text, &voice, &fallback, place).await? else {
            let failed = Refusal(StatusCode::SERVICE_UNAVAILABLE, GATEWAY.at("unspoken"));
            return self.refuse(&failed).await;
        };
        self.recording(wav, opus).await?;
        // The place is kept until it was read: nobody has more than one that waits for that.
        let _ = timeout(SENDING, self.line.answer()).await;
        Ok(())
    }

    async fn hear(&mut self) -> Done {
        let data = whole(&mut self.line, sound::LARGEST).await?;
        let Some(pcm) = sound::recording(&data) else {
            let none = Refusal(StatusCode::BAD_REQUEST, VOICE.at("length"));
            return self.refuse(&none).await;
        };
        let Some(place) = self.speech.places.take(Kind::Hear, &self.asker.account) else {
            let busy = Refusal(StatusCode::TOO_MANY_REQUESTS, VOICE.at("hearing"));
            return self.refuse(&busy).await;
        };
        let timed = Self::began("hear");
        let mut request = None;
        let hears = async {
            let request = request.insert(self.speech.client.hear(pcm).await?);
            heard(request).await
        };
        let Ok(words) = waited(&mut self.line, hears).await else {
            if let Some(mut request) = request {
                self.stopped(&mut request, place).await;
            }
            return Err(Gone);
        };
        self.ended(&timed, None, &words);
        let Ok(words) = words else {
            let refusal = self.speech.not_heard();
            return self.refuse(&refusal).await;
        };
        match self.kept(pcm.to_vec(), words.clone()).await {
            Some(clip) => self.say(json!({"text": words, "clip": clip}), &[]).await,
            None => {
                let failed = Refusal(StatusCode::INTERNAL_SERVER_ERROR, VOICE.at("not_kept"));
                self.refuse(&failed).await
            }
        }
    }

    /// Keeps a recording and its words until its request is sent. Its name, when it could be kept.
    async fn kept(&self, pcm: Vec<u8>, words: String) -> Option<String> {
        let profile = self.profile.clone();
        let kept = spawn_blocking(move || kept::until_sent(&profile, &pcm, &words)).await;
        kept.ok()?.ok()
    }

    async fn sample(&mut self, voice: &str) -> Done {
        let failed = Refusal(StatusCode::NOT_FOUND, VOICE.at("no_sample"));
        let own = of_web(voice, &self.speech.audio)
            .filter(|voice| voice.engine != Engine::Kokoro && voice.grade == "custom");
        let Some(voice) = own.map(|voice| voice.setting()) else {
            return self.refuse(&failed).await;
        };
        let samples = || {
            let samples = self.speech.samples.lock();
            samples.unwrap_or_else(PoisonError::into_inner)
        };
        let kept = samples().get(&voice).cloned();
        let wav = match kept {
            Some(wav) => wav,
            None => {
                static SAMPLES: AtomicU64 = AtomicU64::new(0);
                // An account may have a few at once, as the page asks for them.
                let number = SAMPLES.fetch_add(1, Ordering::Relaxed);
                let whose = format!("{} {number}", self.asker.account);
                let Some(place) = self.speech.places.take(Kind::Sample, &whose) else {
                    let busy = Refusal(StatusCode::TOO_MANY_REQUESTS, VOICE.at("speaking"));
                    return self.refuse(&busy).await;
                };
                let Ok((wav, _)) = self.spoken(SAMPLE, &voice, "", place).await? else {
                    return self.refuse(&failed).await;
                };
                let samples = self.speech.samples.lock();
                let mut samples = samples.unwrap_or_else(PoisonError::into_inner);
                if samples.len() >= MOST_SAMPLES {
                    samples.clear();
                }
                samples.insert(voice, wav.clone());
                wav
            }
        };
        self.recording(wav, false).await
    }
}

/// A saved reply, and where its recording is or will be.
struct Reply {
    text: String,
    /// "" when its chat has none.
    session: String,
    voice: String,
    fallback: String,
    file: String,
}

fn event(about: Value) -> Vec<u8> {
    let mut event = pyjson::dumps(&about);
    event.push('\n');
    event.into_bytes()
}

impl Work {
    async fn reply(&mut self, session: &str, streams: bool, opus: bool) -> Done {
        self.say(json!({"ready": true}), &[]).await?;
        let text = whole(&mut self.line, LARGEST_REPLY).await?;
        let text = String::from_utf8(text).map_err(|_| Gone)?;
        let (voice, fallback) = self.voices().await;
        let named = format!("{voice}\0{fallback}\0{text}");
        let reply = Reply {
            file: format!("reply-{}.wav", &hex(&sha256(named.as_bytes()))[..16]),
            text,
            session: if is_session(session) {
                session.to_owned()
            } else {
                String::new()
            },
            voice,
            fallback,
        };
        if !streams {
            return self.whole_reply(&reply).await;
        }
        let last = match self.events(&reply, opus).await? {
            None => json!({"type": "done"}),
            Some(why) => json!({"type": "error", "error": VOICE.at(why).words()}),
        };
        self.event(last).await?;
        self.say(json!({"over": true}), &[]).await
    }

    async fn event(&mut self, about: Value) -> Done {
        let event = event(about);
        self.give(json!({"event": event.len()}), &event).await
    }

    /// Sends spoken audio as the page's event, as Ogg Opus when it plays that. A `whole` one is a kept
    /// recording.
    async fn audio(&mut self, number: u64, wav: &Bytes, opus: bool, whole: bool) -> Done {
        let packed = match opus {
            true => sound::opus(wav).await,
            false => None,
        };
        let kind = if packed.is_some() { OPUS } else { WAV };
        let data = packed.as_deref().unwrap_or(wav);
        // It is written as it is sent, as a second copy of a long reply is much to hold.
        let head = format!(r#"{{"type": "audio", "seq": {number}, "mime": "{kind}", "data": ""#);
        let end = if whole {
            "\", \"whole\": true}\n"
        } else {
            "\"}\n"
        };
        let size = head.len() + data.len().div_ceil(3) * 4 + end.len();
        self.say(json!({"event": size}), &[]).await?;
        self.say(json!({}), head.as_bytes()).await?;
        for piece in data.chunks(ENCODED_AT_ONCE) {
            let piece = STANDARD.encode(piece);
            self.say(json!({}), piece.as_bytes()).await?;
        }
        self.say(json!({}), end.as_bytes()).await
    }

    /// The recording that is kept of a reply.
    async fn recorded(&self, reply: &Reply) -> Option<Bytes> {
        if reply.session.is_empty() {
            return None;
        }
        let profile = self.profile.clone();
        let (session, file) = (reply.session.clone(), reply.file.clone());
        let read = spawn_blocking(move || kept::reply(&profile, &session, &file)).await;
        Some(read.ok()?.ok()?.into())
    }

    async fn record(&self, reply: &Reply, wav: Bytes) {
        if reply.session.is_empty() {
            return;
        }
        let profile = self.profile.clone();
        let (session, file) = (reply.session.clone(), reply.file.clone());
        let kept = spawn_blocking(move || kept::keep_reply(&profile, &session, &file, &wav)).await;
        if !matches!(kept, Ok(Ok(()))) {
            Event::new(
                Level::Warning,
                "web.speech.not_kept",
                "A spoken reply could not be kept",
            )
            .request(&self.asker.request)
            .code("account", &self.asker.account)
            .outcome(Outcome::Failed)
            .write();
        }
    }

    /// Asks the Python server for a reply that is spoken while it is written, piece by piece, or only
    /// until that is over.
    async fn being_spoken(&mut self, reply: &Reply, streams: bool) -> Option<Talk> {
        if reply.session.is_empty() {
            return None;
        }
        let question = Question::Spoken {
            profile: &self.asker.account,
            session: &reply.session,
            streams,
        };
        let mut talk = self.speech.link.talk(question).await.ok()?;
        talk.give(reply.text.as_bytes()).await.ok()?;
        Some(talk)
    }

    /// Passes on what is spoken already of a reply that is still being written, and then the rest of it
    /// as it comes. How many pieces there were.
    async fn live(&mut self, reply: &Reply, opus: bool) -> Done<u64> {
        let Some(mut spoken) = self.being_spoken(reply, true).await else {
            return Ok(0);
        };
        let mut number = 0;
        loop {
            let next = timeout(STREAMED, next_piece(&mut spoken));
            let Ok(Some(wav)) = waited(&mut self.line, next).await? else {
                return Ok(number);
            };
            self.audio(number, &wav, opus, false).await?;
            number += 1;
        }
    }

    /// Sends a reply's speech as the page's events, each as soon as it is there: the page starts to play
    /// at the first. The name of the words for what went wrong, if that did.
    async fn events(&mut self, reply: &Reply, opus: bool) -> Done<Option<&'static str>> {
        if let Some(wav) = self.recorded(reply).await {
            self.audio(0, &wav, opus, true).await?;
            return Ok(None);
        }
        if self.live(reply, opus).await? > 0 {
            return Ok(None);
        }
        let Some(place) = self.speech.places.take(Kind::Speak, &self.asker.account) else {
            return Ok(Some("speaking"));
        };
        if let Some(wav) = self.recorded(reply).await {
            self.audio(0, &wav, opus, false).await?;
            return Ok(None);
        }
        let timed = Self::began("speak");
        let mut reading = None;
        let read = self.sentences(reply, opus, &mut reading).await;
        let Ok(read) = read else {
            if let Some(mut reading) = reading {
                self.stopped(&mut reading.request, place).await;
            }
            return Err(Gone);
        };
        let said = read.as_ref().map_or(0, |(_, said)| *said);
        self.ended(&timed, Some(said), &read);
        let Ok((wav, _)) = read else {
            return Ok(Some("unspoken"));
        };
        if let Some(wav) = wav {
            self.record(reply, wav).await;
        }
        Ok(None)
    }

    /// Sends each sentence. All of them as one recording, unless their rates differ or there was none,
    /// and how many characters were spoken.
    async fn sentences(
        &mut self,
        reply: &Reply,
        opus: bool,
        reading: &mut Option<Reading>,
    ) -> Done<Result<(Option<Bytes>, u64), Failed>> {
        let Reply {
            text,
            voice,
            fallback,
            ..
        } = reply;
        let speech = Arc::clone(&self.speech);
        let begins = speech.client.read(text, voice, fallback, false);
        let reading = match waited(&mut self.line, begins).await? {
            Ok(begun) => reading.insert(begun),
            Err(failed) => return Ok(Err(failed)),
        };
        // Its sound is taken as it is made, however slowly the page takes it: the process leaves who
        // keeps it waiting.
        let (made, mut sentences) = mpsc::unbounded_channel();
        let reads = async move {
            while let Some(sentence) = reading.next().await? {
                let _ = made.send(sentence); // who takes them is gone only when this is, too
            }
            Ok(())
        };
        let (mut all, mut rate, mut is_even, mut said) = (Vec::new(), 0, true, 0);
        let sends = async {
            for number in 0.. {
                let Some(sentence) = waited(&mut self.line, sentences.recv()).await? else {
                    break;
                };
                let Sentence { pcm, .. } = sentence;
                said += sentence.said;
                is_even &= number == 0 || sentence.rate == rate;
                rate = sentence.rate;
                if number > 0 {
                    let pause = (f64::from(rate) * PAUSE) as usize * 2;
                    all.resize(all.len() + pause, 0);
                }
                all.extend_from_slice(&pcm);
                let wav = sound::wav(&pcm, rate).into();
                drop(pcm);
                self.audio(number, &wav, opus, false).await?;
            }
            Done::Ok(())
        };
        let (_, read) = tokio::try_join!(sends, async { Ok(reads.await) })?;
        if let Err(failed) = read {
            return Ok(Err(failed));
        }
        let has_all = is_even && !all.is_empty();
        Ok(Ok((has_all.then(|| sound::wav(&all, rate).into()), said)))
    }

    async fn whole_reply(&mut self, reply: &Reply) -> Done {
        if let Some(wav) = self.recorded(reply).await {
            return self.recording(wav, false).await;
        }
        if let Some(mut spoken) = self.being_spoken(reply, false).await {
            let ends = timeout(STREAMED, spoken.answer());
            let _ = waited(&mut self.line, ends).await?;
            if let Some(wav) = self.recorded(reply).await {
                return self.recording(wav, false).await;
            }
        }
        let Some(place) = self.speech.places.take(Kind::Speak, &self.asker.account) else {
            let busy = Refusal(StatusCode::TOO_MANY_REQUESTS, VOICE.at("speaking"));
            return self.refuse(&busy).await;
        };
        let wav = match self.recorded(reply).await {
            Some(wav) => wav,
            None => {
                let (text, voice, fallback) = (&reply.text, &reply.voice, &reply.fallback);
                let Ok((wav, _place)) = self.spoken(text, voice, fallback, place).await? else {
                    let failed = Refusal(StatusCode::SERVICE_UNAVAILABLE, VOICE.at("unspoken"));
                    return self.refuse(&failed).await;
                };
                self.record(reply, wav.clone()).await;
                wav
            }
        };
        self.recording(wav, false).await
    }
}

/// The next piece of a reply that is spoken while it is written, and nothing after the last.
async fn next_piece(spoken: &mut Talk) -> Option<Bytes> {
    let (about, _) = spoken.answer().await.ok()?;
    let size = usize::try_from(about.get("piece")?.as_u64()?).ok()?;
    let mut wav = Vec::new();
    while wav.len() < size {
        let (_, more) = spoken.answer().await.ok()?;
        if more.is_empty() {
            return None;
        }
        wav.extend_from_slice(&more);
    }
    Some(wav.into())
}

impl Work {
    async fn dictation(&mut self, ends_by_itself: bool, keeps: bool) -> Done {
        let Some(place) = self.speech.places.take(Kind::Listen, &self.asker.account) else {
            let busy = Refusal(StatusCode::TOO_MANY_REQUESTS, VOICE.at("listening"));
            return self.refuse(&busy).await;
        };
        let speech = Arc::clone(&self.speech);
        let opens = speech.client.listen(ends_by_itself);
        let (Ok(mut listening), place) = self.opened(opens, place).await? else {
            let down = Refusal(StatusCode::SERVICE_UNAVAILABLE, VOICE.at("no_listening"));
            return self.refuse(&down).await;
        };
        let followed = self.follow(&mut listening, keeps).await;
        if !listening.request.is_over() {
            self.stopped(&mut listening.request, place).await;
        }
        followed
    }

    /// Says what is heard while sound comes, and at its end all the words, or why there are none.
    async fn follow(&mut self, listening: &mut Listening, keeps: bool) -> Done {
        self.say(json!({"ready": true}), &[]).await?;
        let not_heard = json!({"error": self.speech.not_heard().1.words()});
        let mut size = 0;
        loop {
            let (about, sound) = self.line.answer().await?;
            size += sound.len();
            if size > sound::LARGEST * 2 {
                return Err(Gone); // it is held to its limit before
            }
            listening.add(&sound);
            if about.get("end") == Some(&true.into()) {
                break;
            }
            let Ok(heard) = waited(&mut self.line, listening.hear()).await? else {
                return self.say(not_heard, &[]).await;
            };
            let heard = json!({"words": heard.words, "ended": heard.ended});
            self.say(heard, &[]).await?;
        }
        let timed = Self::began("dictate");
        let words = waited(&mut self.line, listening.finish()).await?;
        self.ended(&timed, None, &words);
        let Ok(words) = words else {
            return self.say(not_heard, &[]).await;
        };
        let clip = match keeps && !words.is_empty() {
            true => {
                self.kept(listening.recording().to_vec(), words.clone())
                    .await
            }
            false => Some(String::new()),
        };
        let last = match clip {
            Some(clip) => json!({"final": words, "clip": clip}),
            None => json!({"error": VOICE.at("unheard").words()}),
        };
        self.say(last, &[]).await
    }

    async fn wait_for_its_name(&mut self) -> Done {
        let Some(place) = self.speech.places.take(Kind::Wake, &self.asker.account) else {
            let busy = Refusal(StatusCode::TOO_MANY_REQUESTS, VOICE.at("waiting"));
            return self.refuse(&busy).await;
        };
        let speech = Arc::clone(&self.speech);
        let opens = speech.client.wait_for_its_name();
        let (Ok(mut ear), place) = self.opened(opens, place).await? else {
            let down = Refusal(StatusCode::SERVICE_UNAVAILABLE, VOICE.at("no_waiting"));
            return self.refuse(&down).await;
        };
        let ended = async {
            self.say(json!({"ready": true}), &[]).await?;
            loop {
                let (_, sound) = self.line.answer().await?;
                let Ok(wake) = waited(&mut self.line, ear.heard(&sound)).await? else {
                    let lost = json!({"error": VOICE.at("lost").words()});
                    return self.say(lost, &[]).await;
                };
                let told = wake.map_or_else(
                    || json!({}),
                    |wake| json!({"frame": wake.frame, "phrase": wake.phrase}),
                );
                self.say(told, &[]).await?;
            }
        }
        .await;
        if !ear.request.is_over() {
            self.stopped(&mut ear.request, place).await;
        }
        ended
    }
}

#[cfg(test)]
mod tests;
