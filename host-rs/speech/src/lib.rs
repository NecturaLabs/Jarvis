//! Asks the process that holds Jarvis's speech models (`jarvisctl speech`, ADR 0069), over its private
//! socket: `jarvis_host/speechproc/client.py` in Rust.
//!
//! - **It is the only one that loads them.** Without it nothing is spoken or heard, and a request fails
//!   at once. For a short while after it was there, or after this program began, a request first waits
//!   for it to come (back).
//! - **A connection does one request at a time.** A few are kept for the next ones.
//! - **Who stops waiting stops the work**, before the next piece of speech: `Request::stop`, or a
//!   dropped `Request`.

mod listen;
mod request;
mod talk;

use std::{
    io,
    path::{Path, PathBuf},
    sync::{
        Arc, Mutex, MutexGuard, PoisonError,
        atomic::{AtomicU64, Ordering},
    },
    time::Duration,
};

use jarvis_contracts::{Json, LIMITS};
use serde_json::{Value, json};
use tokio::{
    net::UnixStream,
    time::{Instant, sleep, timeout},
};

pub use listen::{Ear, Heard, Listening, Wake};
pub use request::{Failed, Request};
pub use talk::{LONGEST_LINE, MOST_BYTES, PIECE, Talk};

/// `NAME` and `VERSION` in `speechproc/wire.py`.
const NAME: &str = "jarvis-speech";
const VERSION: u64 = 1;
/// How long a request waits for a process that is starting, if it was there, or this client was made,
/// `RECENT` ago at most.
const COMING: Duration = Duration::from_secs(5);
const RECENT: Duration = Duration::from_secs(10);
const RETRY: Duration = Duration::from_millis(50);
/// How long it waits for room at a process that takes no more connections.
const ROOM: Duration = Duration::from_secs(2);
/// Connections kept for the next request.
const MOST_IDLE: usize = 4;
/// The first and the longest wait before `keep` tries again.
const BACKOFF: [Duration; 2] = [Duration::from_millis(500), Duration::from_secs(30)];
/// How long the process may take to say how names sound: without that they are told apart by spelling.
const SOUNDING: Duration = Duration::from_secs(5);
/// Bytes of one text's sound, far past what a voice makes of the longest.
const MOST_SOUND: usize = 256 * 1024 * 1024;
/// Bytes of a text that are read of it (`MAX_WRITTEN`), far past what is spoken of one.
const MOST_WRITTEN: usize = 1024 * 1024;
const NAMES: Json = LIMITS.at("names_heard");
const NAMES_AT_ONCE: usize = NAMES.at("names").whole();
const LONGEST_NAME: usize = NAMES.at("characters").whole();

/// Requests to the speech process with one `[audio]` table.
pub struct Client {
    socket: PathBuf,
    /// The only user whose process is asked: this one's own.
    user: u32,
    hello: Value,
    numbers: AtomicU64,
    state: Mutex<State>,
}

struct State {
    idle: Vec<Talk>,
    /// When it was there last; at first, when this was made.
    there: Instant,
}

impl Client {
    /// Asks the process at `socket` as `lane` (`web` or `tool`), with the settings in `audio`, all of that
    /// section with its defaults, and the models in `data`.
    pub fn new(socket: PathBuf, lane: &str, data: &Path, audio: &Value) -> Arc<Self> {
        let hello = json!({
            "hello": NAME,
            "version": VERSION,
            "as": lane,
            "data_dir": data,
            "audio": audio,
        });
        let state = State {
            idle: Vec::new(),
            there: Instant::now(),
        };
        Arc::new(Self {
            socket,
            user: rustix::process::getuid().as_raw(),
            hello,
            numbers: AtomicU64::new(1),
            state: Mutex::new(state),
        })
    }

    fn state(&self) -> MutexGuard<'_, State> {
        self.state.lock().unwrap_or_else(PoisonError::into_inner)
    }

    /// Notes that it was there until now, so that the next request waits for it.
    fn was_there(&self) {
        self.state().there = Instant::now();
    }

    fn done_with(&self, talk: Talk) {
        let mut state = self.state();
        state.there = Instant::now();
        if state.idle.len() < MOST_IDLE {
            state.idle.push(talk);
        }
    }

    /// A new connection that has said hello.
    async fn connect(&self) -> Result<Talk, Failed> {
        let until = Instant::now() + ROOM;
        let socket = loop {
            match UnixStream::connect(&self.socket).await {
                Ok(socket) => break socket,
                // It takes no more of them just now.
                Err(error)
                    if error.kind() == io::ErrorKind::WouldBlock && Instant::now() < until =>
                {
                    sleep(RETRY).await;
                }
                Err(_) => return Err(Failed::Down("not-there")),
            }
        };
        let strange = Failed::Down("a-stranger");
        let mut talk = Talk::from(socket);
        // Another user's process is told nothing.
        if !talk.is_of(self.user) {
            return Err(strange);
        }
        let greets = async {
            talk.say(self.hello.clone(), &[]).await?;
            talk.answer().await
        };
        let Ok(Ok((said, _))) = timeout(request::SILENT, greets).await else {
            return Err(strange);
        };
        if let Some(kind) = said.get("error").and_then(Value::as_str) {
            return Err(Failed::of(kind));
        }
        if said.get("hello") != Some(&NAME.into()) || said.get("version") != Some(&VERSION.into()) {
            return Err(strange);
        }
        self.was_there();
        Ok(talk)
    }

    /// A connection nobody uses. Who `may_wait` waits for a process that is starting.
    async fn line(&self, may_wait: bool) -> Result<Talk, Failed> {
        let until = {
            let mut state = self.state();
            while let Some(talk) = state.idle.pop() {
                if talk.is_quiet() {
                    return Ok(talk);
                }
            }
            let is_coming = may_wait && state.there.elapsed() < RECENT;
            Instant::now() + if is_coming { COMING } else { Duration::ZERO }
        };
        loop {
            match self.connect().await {
                Err(failed) if Instant::now() >= until => return Err(failed),
                Err(_) => sleep(RETRY).await,
                talk => return talk,
            }
        }
    }

    async fn begin(
        self: &Arc<Self>,
        does: &str,
        mut about: Value,
        may_wait: bool,
    ) -> Result<Request, Failed> {
        let talk = self.line(may_wait).await?;
        let id = self.numbers.fetch_add(1, Ordering::Relaxed);
        let mut request = Request::new(Arc::clone(self), talk, id);
        about["do"] = does.into();
        request.send(about, &[]).await?;
        Ok(request)
    }

    /// A request that is one message each way. It waits for no process that is starting.
    async fn ask(self: &Arc<Self>, does: &str, about: Value) -> Result<Value, Failed> {
        let mut request = self.begin(does, about, false).await?;
        Ok(request.answer().await?.0)
    }

    /// Whether the process is there now.
    pub async fn is_there(&self) -> bool {
        let talk = self.line(false).await;
        talk.map(|talk| self.done_with(talk)).is_ok()
    }

    /// Whether speech becomes text now.
    pub async fn hears(self: &Arc<Self>) -> bool {
        let said = self.ask("status", json!({})).await;
        said.is_ok_and(|said| said.get("hearing") == Some(&"available".into()))
    }

    /// The words of a piece of a video's sound, in any language, where making them may take `limit`
    /// seconds.
    pub async fn hear_video(self: &Arc<Self>, sound: &[u8], limit: f64) -> Result<String, Failed> {
        let mut request = self.begin("hear", json!({"video_s": limit}), true).await?;
        request.give(sound).await?;
        words(&request.answer().await?.0)
    }

    /// How each name sounds, as phonemes, and nothing for one of which that is not known: the names are
    /// then told apart by their spelling alone. Of a long name the beginning counts.
    pub async fn sounds(self: &Arc<Self>, names: &[String]) -> Vec<Option<String>> {
        let mut all = Vec::with_capacity(names.len());
        let until = Instant::now() + SOUNDING;
        for some in names.chunks(NAMES_AT_ONCE) {
            let cut = |name: &String| name.chars().take(LONGEST_NAME).collect();
            let asked: Vec<String> = some.iter().map(cut).collect();
            let said = tokio::time::timeout_at(until, self.ask("sounds", json!({"names": asked})));
            let Ok(Ok(said)) = said.await else {
                break; // one that is slow or gone is not asked for each fifty again
            };
            let sounds = said.get("sounds").and_then(Value::as_array);
            let Some(sounds) = sounds.filter(|sounds| sounds.len() == some.len()) else {
                break;
            };
            all.extend(sounds.iter().map(|sound| sound.as_str().map(str::to_owned)));
        }
        all.resize(names.len(), None);
        all
    }

    /// Turns a recording into words: 16-bit samples, one channel, at the rate that is listened at. The
    /// words come with `heard`.
    pub async fn hear(self: &Arc<Self>, sound: &[u8]) -> Result<Request, Failed> {
        let mut request = self.begin("hear", json!({}), true).await?;
        request.give(sound).await?;
        Ok(request)
    }

    /// Has a text read aloud that was written to be read, sentence by sentence or `whole`.
    pub async fn read(
        self: &Arc<Self>,
        text: &str,
        voice: &str,
        fallback: &str,
        whole: bool,
    ) -> Result<Reading, Failed> {
        let about = json!({"voice": voice, "fallback": fallback, "whole": whole});
        let mut request = self.begin("read", about, true).await?;
        let text = &text[..text.floor_char_boundary(MOST_WRITTEN)];
        request.give(text.as_bytes()).await?;
        Ok(Reading {
            request,
            pcm: Vec::new(),
            size: 0,
            rate: 0,
        })
    }

    /// Has `voices` loaded, now and each time the process is there again, for as long as this runs.
    pub async fn keep(self: Arc<Self>, voices: Vec<String>) {
        let [mut wait, longest] = BACKOFF;
        loop {
            // A new connection: a kept one may still be open to a process that is ending.
            if let Ok(mut line) = self.connect().await {
                [wait, _] = BACKOFF;
                for voice in &voices {
                    // One that cannot be loaded keeps no other back.
                    let _ = self.ask("load", json!({"voice": voice})).await;
                }
                let _ = line.answer().await; // nothing comes until the process ends
                self.was_there();
            }
            sleep(wait).await;
            wait = longest.min(wait * 2);
        }
    }
}

/// The words of `Client::hear`.
pub async fn heard(request: &mut Request) -> Result<String, Failed> {
    words(&request.answer().await?.0)
}

fn words(said: &Value) -> Result<String, Failed> {
    match said.get("words") {
        None => Ok(String::new()),
        Some(Value::String(words)) => Ok(words.clone()),
        Some(_) => Err(Failed::Down("a-stranger")),
    }
}

/// A text while it is read aloud.
pub struct Reading {
    pub request: Request,
    /// The sound of the sentence that is spoken now, and of all together how many bytes.
    pcm: Vec<u8>,
    size: usize,
    rate: u32,
}

/// The sound of a sentence: 16-bit samples, one channel.
#[derive(Debug, PartialEq, Eq)]
pub struct Sentence {
    pub pcm: Vec<u8>,
    pub rate: u32,
    /// How many characters were spoken.
    pub said: u64,
}

impl Reading {
    /// The next sentence, and nothing after the last. Whoever stops waiting loses none.
    pub async fn next(&mut self) -> Result<Option<Sentence>, Failed> {
        const STRANGE: Failed = Failed::Down("a-stranger");
        loop {
            if self.request.is_over() {
                return Ok(None);
            }
            let (about, pcm) = self.request.answer().await?;
            if self.request.is_over() {
                return match self.pcm.is_empty() {
                    true => Ok(None),
                    false => Err(STRANGE),
                };
            }
            if let Some(said) = about.get("said") {
                let said = said.as_u64().ok_or(STRANGE)?;
                let pcm = std::mem::take(&mut self.pcm);
                if pcm.is_empty() {
                    return Err(STRANGE);
                }
                let rate = self.rate;
                return Ok(Some(Sentence { pcm, rate, said }));
            }
            let rate = about.get("rate").and_then(Value::as_u64).unwrap_or(0);
            self.rate = u32::try_from(rate).map_err(|_| STRANGE)?;
            self.size += pcm.len();
            if pcm.is_empty() || self.rate == 0 || self.size > MOST_SOUND {
                return Err(STRANGE);
            }
            self.pcm.extend_from_slice(&pcm);
        }
    }
}

#[cfg(test)]
mod tests;
