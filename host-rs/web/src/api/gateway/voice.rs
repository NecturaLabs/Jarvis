//! The terminal client's voice: what is said over a WebSocket becomes words, a wake word is listened
//! for, and a text is spoken.
//!
//! The models are in the Python server, or its speech process, and get the sound over a talk of
//! their own (`link::Talk`). What a client says is read here: while a piece of its sound is worked
//! on, the rest waits in its socket.

use std::{collections::BTreeMap, sync::Arc, time::Duration};

use bytes::{Bytes, BytesMut};
use http::StatusCode;
use jarvis_contracts::{Json, LIMITS};
use serde_json::{Value, json};
use tokio::{
    io::{AsyncRead, AsyncWrite},
    runtime::Handle,
    task::spawn_blocking,
    time::{Instant, sleep_until},
};

use super::{Guest, TEXTS};
use crate::{
    api::{Answer, Api, Asked, Content, Halt, Said, files},
    link::{Question, Talk},
    socket::{Gone, NO_TEXT, NORMAL, Socket},
    store::{hex, sha256},
    words::strip,
};

pub const LISTEN: &str = "/gateway/v1/listen";
pub const WAKE_LISTEN: &str = "/gateway/v1/wake-listen";
pub const SPEECH: &str = "/gateway/v1/speech";
/// A text to speak and what is around it.
pub const LARGEST_BODY: usize = LIMITS.at("speech").at("request_bytes").whole();
const LONGEST_TEXT: usize = LIMITS.at("speech").at("request_characters").whole();

const OWN: Json = LIMITS.at("listen");
const WAKE: Json = LIMITS.at("wake_listen");
/// The bytes of a second of sound: 16-bit samples, one channel.
const SECOND: usize = LIMITS.at("audio").at("rate_hz").whole() * 2;
const LONGEST: Duration = seconds(LIMITS.at("audio").at("recording_s"));
const LONGEST_SOUND: usize = LIMITS.at("audio").at("recording_s").whole() * SECOND;
/// How much longer than its sound a dictation may take.
const LATE: Duration = seconds(OWN.at("late_s"));
/// How long a client may send nothing.
const IDLE: Duration = seconds(OWN.at("idle_s"));
const WAKE_IDLE: Duration = seconds(WAKE.at("idle_s"));
/// How often a client that waits for the wake word hears that the server is there.
const ALIVE: Duration = seconds(WAKE.at("alive_s"));
/// How often the sign-in is checked again.
const CHECK: Duration = seconds(OWN.at("check_s"));
const LONGEST_COMMAND: usize = OWN.at("text_bytes").whole();
/// What the wake word is listened for in.
const FRAME: usize = WAKE.at("frame_samples").whole() * 2;
const LONGEST_BURST: usize = WAKE.at("burst_s").whole() * SECOND;
/// With what the client finds speech by itself.
const FINDS_SPEECH: [&str; 4] = LIMITS.at("speech_burst").names();
/// The most sound that is heard at once, of what came while the last was worked on.
const AT_ONCE: usize = 64 * 1024;

const fn seconds(limit: Json) -> Duration {
    Duration::from_secs(limit.whole() as u64)
}

/// What the Python server refused, if it did.
fn refused(answer: &Value) -> anyhow::Result<Option<Said>> {
    let Some(status) = answer.get("status").and_then(Value::as_u64) else {
        return Ok(None);
    };
    let status = StatusCode::from_u16(status.try_into()?)?;
    let words = answer.get("why").and_then(Value::as_str);
    Ok(Some(Said::error(status, words.unwrap_or_default())))
}

impl Api {
    /// Whether a wake word can be listened for here, and how the client finds speech.
    pub(super) fn wake_info(&self, asked: &Asked<'_>, _: &str) -> Answer {
        let info = self.ask(Question::WakeInfo)?;
        let said = refused(&info)?.unwrap_or_else(|| Said::json(StatusCode::OK, &info));
        Ok(files::shown(asked, said))
    }

    /// The public model with which a client finds speech by itself.
    pub(super) fn vad_model(&self, asked: &Asked<'_>, profile: &str) -> Answer {
        let request = asked.request;
        let mut said = self.given(Question::VadModel { request, profile })?;
        if said.status == StatusCode::OK
            && let Content::Whole(model) = &said.body
        {
            let digest = hex(&sha256(model));
            said.extra.push(("ETag", format!("\"{digest}\"")));
            said.extra.push(("X-Content-SHA256", digest));
        }
        Ok(files::shown(asked, said))
    }

    /// A text spoken in the voice the account chose.
    pub(super) fn speech(&self, asked: &Asked<'_>, profile: &str) -> Answer {
        if let Some(said) = refused(&self.ask(Question::Voice)?)? {
            return Ok(files::shown(asked, said));
        }
        let text = asked.words("text").unwrap_or_default();
        let said = if strip(text).is_empty() || text.chars().count() > LONGEST_TEXT {
            let words = TEXTS.at("no_words").words();
            let words = words.replace("{most}", &LONGEST_TEXT.to_string());
            Said::error(StatusCode::BAD_REQUEST, &words)
        } else {
            self.given(Question::Speak {
                request: asked.request,
                profile,
                text: strip(text),
                opus: asked.words("format") == Some("opus"),
            })?
        };
        Ok(files::shown(asked, said))
    }

    /// The bytes the Python server gives for a question, or what it says instead.
    fn given(&self, question: Question<'_>) -> anyhow::Result<Said> {
        Handle::current().block_on(async {
            let mut talk = self.link.talk(question).await?;
            let (about, _) = talk.answer().await?;
            if let Some(said) = refused(&about)? {
                return Ok(said);
            }
            let words = |name| about.get(name).and_then(Value::as_str).unwrap_or_default();
            let size = about.get("size").and_then(Value::as_u64).unwrap_or(0);
            let size = usize::try_from(size)?;
            let mut whole = BytesMut::with_capacity(size);
            while whole.len() < size {
                whole.extend_from_slice(&talk.answer().await?.1);
            }
            Ok(Said {
                status: StatusCode::OK,
                kind: words("kind").to_owned(),
                body: whole.freeze().into(),
                extra: vec![files::attachment(words("name"))],
                sign_in: None,
            })
        })
    }
}

/// A socket on which a computer is listened to.
pub struct Voice {
    guest: Guest,
    talk: Talk,
    waits_for_its_name: bool,
}

/// Why a client is no longer listened to.
#[derive(Debug, PartialEq)]
enum Stop {
    Gone,
    /// It is told this.
    Because(&'static str),
    /// It sent a text that is none.
    NoText,
}

impl From<Gone> for Stop {
    fn from(_: Gone) -> Self {
        Self::Gone
    }
}

/// The Python server ended the talk without a word: there is nothing to say.
impl From<anyhow::Error> for Stop {
    fn from(_: anyhow::Error) -> Self {
        Self::Gone
    }
}

impl Guest {
    /// What listens to this computer, or what is said when nothing does.
    pub(super) async fn voice(self, path: &str, query: &str) -> Result<Voice, Result<Said, Halt>> {
        let waits_for_its_name = path == WAKE_LISTEN;
        let talk = if waits_for_its_name {
            self.talk(Question::WakeEar {
                request: &self.request,
                profile: &self.account,
            })
            .await
        } else {
            self.dictation(query == "request=1").await
        };
        match talk {
            Ok(Ok(talk)) => Ok(Voice {
                guest: self,
                talk,
                waits_for_its_name,
            }),
            Ok(Err(said)) => Err(Ok(said)),
            Err(_) => Err(Err(Halt::HandOn)),
        }
    }

    async fn dictation(&self, ends_by_itself: bool) -> anyhow::Result<Result<Talk, Said>> {
        self.talk(Question::Dictation {
            request: &self.request,
            profile: &self.account,
            ends_by_itself,
        })
        .await
    }

    async fn talk(&self, question: Question<'_>) -> anyhow::Result<Result<Talk, Said>> {
        let mut talk = self.api.link.talk(question).await?;
        let (first, _) = talk.answer().await?;
        Ok(refused(&first)?.map_or(Ok(talk), Err))
    }

    /// Whether its account may still use Jarvis from here.
    fn is_signed_in(&self) -> bool {
        matches!(self.api.may_use(&self.bearer), Ok(Some(account)) if account == self.account)
    }
}

impl Voice {
    /// Listens until the client leaves, or has been told all.
    pub async fn serve<S>(self, client: Socket<S>)
    where
        S: AsyncRead + AsyncWrite + Unpin + Send,
    {
        let Self {
            guest,
            talk,
            waits_for_its_name,
        } = self;
        let guest = Arc::new(guest);
        let same = Arc::clone(&guest);
        let mut client = Client::new(client, move || same.is_signed_in());
        let stop = if waits_for_its_name {
            client.wait_for_its_name(&guest, talk).await
        } else {
            client.say(&json!({"type": "ready"}));
            let asks = Asks::Page;
            let heard = client.dictate(talk, BytesMut::new(), asks).await;
            heard.err().unwrap_or(Stop::Because(""))
        };
        match stop {
            Stop::Because(why) => client.socket.close(NORMAL, why).await,
            Stop::NoText => client.socket.close(NO_TEXT, "").await,
            Stop::Gone => {}
        }
    }
}

/// What a client can do during a dictation.
#[derive(Clone, Copy, PartialEq)]
enum Asks {
    /// Only say that it is done. When it sends nothing it is gone.
    Page,
    /// Also end it without words, and ask whether the server is there. When it sends nothing, the
    /// words so far are all.
    AfterTheWakeWord,
}

/// What a client said.
#[derive(Debug)]
enum Heard {
    Sound(BytesMut),
    /// The type of a message, or "" for one that says nothing.
    Command(String),
    /// Nothing, for as long as it was waited for.
    Nothing,
}

/// The client's end, with what came of its messages.
struct Client<S> {
    is_signed_in: Arc<dyn Fn() -> bool + Send + Sync>,
    socket: Socket<S>,
    /// A text of which more must come.
    text: Vec<u8>,
    /// What came right after some sound.
    next: Option<Result<Heard, Stop>>,
    /// When the sign-in is checked again.
    check: Instant,
}

impl<S: AsyncRead + AsyncWrite + Unpin + Send> Client<S> {
    fn new(socket: Socket<S>, is_signed_in: impl Fn() -> bool + Send + Sync + 'static) -> Self {
        Self {
            is_signed_in: Arc::new(is_signed_in),
            socket,
            text: Vec::new(),
            next: None,
            check: Instant::now() + CHECK,
        }
    }

    fn say(&mut self, words: &Value) {
        self.socket.say(&words.to_string());
    }

    /// What the client says next, but not after `until`.
    async fn hear(&mut self, until: Instant) -> Result<Heard, Stop> {
        loop {
            if Instant::now() >= self.check {
                let is_signed_in = Arc::clone(&self.is_signed_in);
                if !matches!(spawn_blocking(move || is_signed_in()).await, Ok(true)) {
                    return Err(Stop::Because("signed out"));
                }
                self.check = Instant::now() + CHECK;
            }
            if let Some(next) = self.next.take() {
                return next;
            }
            tokio::select! {
                biased;
                heard = piece(&mut self.socket, &mut self.text) => return heard,
                () = sleep_until(until.min(self.check)) => {}
            }
            if Instant::now() >= until {
                return Ok(Heard::Nothing);
            }
        }
    }

    /// Adds the sound that is already here to `sound`.
    async fn gather(&mut self, sound: &mut BytesMut) {
        while self.next.is_none() && sound.len() < AT_ONCE {
            let more = tokio::select! {
                biased;
                heard = piece(&mut self.socket, &mut self.text) => heard,
                () = std::future::ready(()) => return,
            };
            match more {
                Ok(Heard::Sound(more)) => sound.extend_from_slice(&more),
                other => self.next = Some(other),
            }
        }
    }

    /// Listens for the wake word, and to the request after it, again and again.
    async fn wait_for_its_name(&mut self, guest: &Guest, mut ear: Talk) -> Stop {
        loop {
            let rest = match self.waited(&mut ear).await {
                Ok(rest) => rest,
                Err(stop) => {
                    ear.over().await;
                    return stop;
                }
            };
            let said = match guest.dictation(true).await {
                Ok(Ok(talk)) => self.dictate(talk, rest, Asks::AfterTheWakeWord).await,
                Ok(Err(refused)) => {
                    self.say(&json!({"type": "error", "error": words_of(&refused)}));
                    Ok(())
                }
                Err(_) => Err(Stop::Gone),
            };
            if let Err(stop) = said {
                ear.over().await;
                return stop;
            }
        }
    }

    /// Waits for the wake word, and returns the sound that came after it.
    async fn waited(&mut self, ear: &mut Talk) -> Result<BytesMut, Stop> {
        let vad = FINDS_SPEECH.map(|name| (name, LIMITS.at("speech_burst").at(name).number()));
        let vad = BTreeMap::from(vad);
        self.say(&json!({"type": "ready", "mode": "wake", "vad": vad}));
        let mut burst = Burst::default();
        let mut gone = Instant::now() + WAKE_IDLE;
        let mut tell = Instant::now() + ALIVE;
        loop {
            let heard = self.hear(gone.min(tell)).await?;
            let now = Instant::now();
            if now >= tell {
                tell = now + ALIVE;
                self.say(&json!({"type": "alive"}));
            }
            match heard {
                Heard::Nothing if now >= gone => return Err(Stop::Because("idle")),
                Heard::Nothing => continue,
                Heard::Command(command) => match command.as_str() {
                    "stop" => return Err(Stop::Because("stopped")),
                    "ping" => self.say(&json!({"type": "pong"})),
                    "burst_start" => burst = Burst::begun(),
                    "burst_end" => burst = Burst::default(),
                    _ => {}
                },
                Heard::Sound(sound) => {
                    let whole = burst.take(&sound);
                    if whole.is_empty() {
                        gone = Instant::now() + WAKE_IDLE;
                        continue;
                    }
                    ear.say(json!({}), &whole).await?;
                    let (heard, _) = ear.answer().await?;
                    if let Some(error) = heard.get("error") {
                        self.say(&json!({"type": "error", "error": error}));
                        return Err(Stop::Because("stopped listening"));
                    }
                    if let Some(frame) = heard.get("frame").and_then(Value::as_u64) {
                        let frame = usize::try_from(frame).unwrap_or(0);
                        self.say(&json!({"type": "wake", "phrase": heard.get("phrase")}));
                        return Ok(burst.after(whole, (frame + 1) * FRAME));
                    }
                }
            }
            gone = Instant::now() + WAKE_IDLE;
        }
    }

    /// Sends the words of what is said as they are heard, and all of them at its end. An error
    /// means that the client is to hear no more.
    async fn dictate(&mut self, talk: Talk, first: BytesMut, asks: Asks) -> Result<(), Stop> {
        let mut talk = talk;
        let last = match self.follow(&mut talk, first, asks).await? {
            End::Cancelled => json!({"type": "cancelled"}),
            End::Failed(error) => json!({"type": "error", "error": error}),
            End::Over(rest) => {
                self.socket.flush().await?;
                talk.say(json!({"end": true}), &rest).await?;
                let (last, _) = talk.answer().await?;
                match (last.get("final"), last.get("error")) {
                    (Some(words), _) => json!({"type": "final", "text": words, "clip": ""}),
                    (None, error) => json!({"type": "error", "error": error}),
                }
            }
        };
        // The next one may begin as soon as this one is told.
        talk.over().await;
        self.say(&last);
        self.socket.flush().await?;
        Ok(())
    }

    async fn follow(&mut self, talk: &mut Talk, first: BytesMut, asks: Asks) -> Result<End, Stop> {
        let ends = Instant::now() + LONGEST + LATE;
        let (mut sound, mut size, mut shown) = (first, 0, String::new());
        loop {
            if !sound.is_empty() {
                self.gather(&mut sound).await;
                if matches!(&self.next, Some(Ok(Heard::Command(command))) if command == "stop") {
                    self.next = None;
                    return Ok(End::Over(sound)); // what is heard at the end is all of it
                }
                size += sound.len();
                talk.say(json!({}), &sound).await?;
                sound.clear();
                let (heard, _) = talk.answer().await?;
                if let Some(error) = heard.get("error") {
                    return Ok(End::Failed(error.clone()));
                }
                let words = heard.get("words").and_then(Value::as_str);
                if let Some(words) = words.filter(|words| !words.is_empty() && *words != shown) {
                    words.clone_into(&mut shown);
                    self.say(&json!({"type": "words", "text": words}));
                }
                if heard.get("ended") == Some(&true.into()) || size >= LONGEST_SOUND {
                    return Ok(End::Over(sound));
                }
            }
            let now = Instant::now();
            if now >= ends {
                return Ok(End::Over(sound));
            }
            match self.hear(ends.min(now + IDLE)).await? {
                Heard::Sound(more) => sound = more,
                Heard::Nothing if asks == Asks::Page && Instant::now() < ends => {
                    return Err(Stop::Gone);
                }
                Heard::Nothing => return Ok(End::Over(sound)),
                Heard::Command(command) => match (command.as_str(), asks) {
                    ("stop", _) => return Ok(End::Over(sound)),
                    ("cancel", Asks::AfterTheWakeWord) => return Ok(End::Cancelled),
                    ("ping", Asks::AfterTheWakeWord) => self.say(&json!({"type": "pong"})),
                    _ => {}
                },
            }
        }
    }
}

/// How a dictation ended.
enum End {
    /// With the sound that was not listened to yet.
    Over(BytesMut),
    Cancelled,
    /// With what the client is told.
    Failed(Value),
}

fn words_of(said: &Said) -> String {
    let Content::Whole(body) = &said.body else {
        return String::new();
    };
    let words: Option<Value> = serde_json::from_slice(body).ok();
    let error = words
        .as_ref()
        .and_then(|words| words.get("error")?.as_str());
    error.unwrap_or_default().to_owned()
}

/// The next sound, or a whole text. Whoever stops waiting loses nothing.
async fn piece<S>(socket: &mut Socket<S>, text: &mut Vec<u8>) -> Result<Heard, Stop>
where
    S: AsyncRead + AsyncWrite + Unpin,
{
    loop {
        let piece = socket.piece().await?;
        if !piece.is_text {
            if piece.bytes.is_empty() {
                continue;
            }
            return Ok(Heard::Sound(piece.bytes));
        }
        text.extend_from_slice(&piece.bytes);
        if text.len() > LONGEST_COMMAND {
            return Err(Stop::Gone);
        }
        if piece.is_last {
            let whole = String::from_utf8(std::mem::take(text)).map_err(|_| Stop::NoText)?;
            let said: Option<Value> = serde_json::from_str(&whole).ok();
            let kind = said.as_ref().and_then(|said| said.get("type")?.as_str());
            return Ok(Heard::Command(kind.unwrap_or_default().to_owned()));
        }
    }
}

/// The sound of one time somebody speaks. What comes outside of one is what the client still sent
/// of the last request when that had ended.
#[derive(Default)]
struct Burst {
    is_on: bool,
    size: usize,
    /// Less than a frame.
    rest: BytesMut,
}

impl Burst {
    fn begun() -> Self {
        Self {
            is_on: true,
            ..Self::default()
        }
    }

    /// The whole frames to listen to, now that `sound` came.
    fn take(&mut self, sound: &[u8]) -> Bytes {
        if !self.is_on {
            return Bytes::new();
        }
        self.size += sound.len();
        if self.size > LONGEST_BURST {
            self.rest.clear();
            return Bytes::new();
        }
        self.rest.extend_from_slice(sound);
        let whole = self.rest.len() / FRAME * FRAME;
        self.rest.split_to(whole).freeze()
    }

    /// The sound after the first `end` bytes of `whole`, the last that was taken.
    fn after(mut self, whole: Bytes, end: usize) -> BytesMut {
        let mut after = BytesMut::from(whole.get(end..).unwrap_or_default());
        after.extend_from_slice(&self.rest.split());
        after
    }
}

#[cfg(test)]
mod tests {
    use std::sync::atomic::{AtomicBool, Ordering};

    use tokio::io::{AsyncReadExt as _, AsyncWriteExt as _, DuplexStream, duplex};

    use super::*;

    /// A client that is listened to, its own end, and whether it is signed in.
    fn client() -> (Client<DuplexStream>, DuplexStream, Arc<AtomicBool>) {
        let (server, client) = duplex(1 << 20);
        let is_signed_in = Arc::new(AtomicBool::new(true));
        let same = Arc::clone(&is_signed_in);
        let socket = Socket::new(server, BytesMut::new(), "");
        let listened = Client::new(socket, move || same.load(Ordering::Relaxed));
        (listened, client, is_signed_in)
    }

    /// A frame as a client sends it, with a mask that changes nothing.
    fn frame(kind: u8, said: &[u8]) -> Vec<u8> {
        let mut frame = vec![0x80 | kind];
        match said.len() {
            length @ ..=125 => frame.push(0x80 | length as u8),
            length => {
                frame.push(0x80 | 126);
                frame.extend_from_slice(&u16::try_from(length).unwrap().to_be_bytes());
            }
        }
        frame.extend_from_slice(&[0; 4]);
        frame.extend_from_slice(said);
        frame
    }

    /// Answers every piece of sound as the Python server does that hears nothing in it, and tells
    /// how much came.
    async fn hears_nothing(mut python: Talk) -> usize {
        let mut size = 0;
        while let Ok((said, sound)) = python.answer().await {
            size += sound.len();
            let is_over = said.get("end").is_some();
            let answer = if is_over {
                json!({"final": "all of it"})
            } else {
                json!({"words": "", "ended": false})
            };
            if python.say(answer, &[]).await.is_err() || is_over {
                break;
            }
        }
        size
    }

    /// All that a client was sent, but for the handshake.
    async fn told(mut client: DuplexStream, listened: Client<DuplexStream>) -> String {
        drop(listened);
        let mut told = Vec::new();
        client.read_to_end(&mut told).await.unwrap();
        let told = String::from_utf8_lossy(&told).into_owned();
        told.split_once("\r\n\r\n").unwrap().1.to_owned()
    }

    #[tokio::test(start_paused = true)]
    async fn a_page_that_says_nothing_is_gone_and_a_request_is_over() {
        for (asks, ends) in [
            (Asks::Page, Err(Stop::Gone)),
            (Asks::AfterTheWakeWord, Ok(())),
        ] {
            let (mut listened, mut page, _) = client();
            let (talk, python) = Talk::pair();
            let python = tokio::spawn(hears_nothing(python));
            page.write_all(&frame(2, &[1; 500])).await.unwrap();
            let began = Instant::now();
            let ended = listened.dictate(talk, BytesMut::from("ab"), asks).await;
            assert_eq!(ended, ends);
            assert!((IDLE..IDLE + CHECK).contains(&began.elapsed()));
            assert_eq!(python.await.unwrap(), 502);
            let told = told(page, listened).await;
            assert_eq!(told.contains("all of it"), ends.is_ok(), "{told:?}");
        }
    }

    #[tokio::test(start_paused = true)]
    async fn a_dictation_ends_at_its_longest_sound_and_its_longest_time() {
        let (mut listened, mut page, _) = client();
        let (talk, python) = Talk::pair();
        let python = tokio::spawn(hears_nothing(python));
        let sends =
            tokio::spawn(
                async move { while page.write_all(&frame(2, &[1; SECOND])).await.is_ok() {} },
            );
        let ended = listened.dictate(talk, BytesMut::new(), Asks::Page).await;
        assert_eq!(ended, Ok(()));
        let heard = python.await.unwrap();
        assert!((LONGEST_SOUND..LONGEST_SOUND + 2 * AT_ONCE).contains(&heard));
        drop(listened);
        sends.await.unwrap();

        let (mut listened, mut page, _) = client();
        let (talk, python) = Talk::pair();
        tokio::spawn(hears_nothing(python));
        let sends = tokio::spawn(async move {
            while page.write_all(&frame(1, b"{}")).await.is_ok() {
                tokio::time::sleep(IDLE / 2).await;
            }
        });
        let began = Instant::now();
        let ended = listened.dictate(talk, BytesMut::new(), Asks::Page).await;
        assert_eq!(ended, Ok(()));
        assert_eq!(began.elapsed().as_secs(), (LONGEST + LATE).as_secs());
        drop(listened);
        sends.await.unwrap();
    }

    #[tokio::test(start_paused = true)]
    async fn who_waits_for_its_name_hears_that_the_server_is_there() {
        let (mut listened, mut computer, _) = client();
        let (mut ear, _python) = Talk::pair();
        computer.write_all(&frame(2, &[1; 500])).await.unwrap(); // no burst, but a sign of life
        let began = Instant::now();
        let ended = listened.waited(&mut ear).await;
        assert_eq!(ended, Err(Stop::Because("idle")));
        assert!((WAKE_IDLE..WAKE_IDLE + CHECK).contains(&began.elapsed()));
        listened.socket.flush().await.unwrap();
        let told = told(computer, listened).await;
        let times = WAKE_IDLE.as_secs() / ALIVE.as_secs();
        assert!((times - 1..=times).contains(&(told.matches("alive").count() as u64)));
        assert_eq!(told.matches(r#""mode":"wake""#).count(), 1);
    }

    #[tokio::test(start_paused = true)]
    async fn who_is_signed_out_is_told_so_at_the_next_look() {
        let (mut listened, mut computer, is_signed_in) = client();
        let (mut ear, _python) = Talk::pair();
        is_signed_in.store(false, Ordering::Relaxed);
        let ping = frame(1, br#"{"type": "ping"}"#);
        let sends = tokio::spawn(async move {
            while computer.write_all(&ping).await.is_ok() {
                tokio::time::sleep(CHECK / 10).await;
            }
        });
        let began = Instant::now();
        let ended = listened.waited(&mut ear).await;
        assert_eq!(ended, Err(Stop::Because("signed out")));
        assert!((CHECK..CHECK * 2).contains(&began.elapsed()));
        drop(listened);
        sends.await.unwrap();
    }

    #[test]
    fn a_burst_gives_whole_frames_and_what_came_after_the_wake_word() {
        let mut burst = Burst::default();
        assert!(burst.take(&[1; FRAME]).is_empty(), "nobody speaks");
        burst = Burst::begun();
        assert!(burst.take(&[1; FRAME - 1]).is_empty());
        assert_eq!(burst.take(&[2; 2]).len(), FRAME);
        let whole = burst.take(&[3; FRAME * 3]);
        assert_eq!((whole.len(), whole[0], whole[1]), (FRAME * 3, 2, 3));
        assert_eq!(burst.after(whole, FRAME).len(), FRAME * 2 + 1);

        burst = Burst::begun();
        let mut size = 0;
        while !burst.take(&[1; FRAME]).is_empty() {
            size += FRAME;
        }
        assert!(size <= LONGEST_BURST && size + FRAME > LONGEST_BURST);
        assert!(burst.take(&[1; FRAME]).is_empty());
    }
}
