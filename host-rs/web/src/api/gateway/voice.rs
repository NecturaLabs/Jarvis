//! The voice of the terminal client, and what the page has of the same (`api::voice`): what is said
//! over a WebSocket becomes words, a wake word is listened for, and a text is spoken.
//!
//! The models are in a process of their own and get the sound over a talk (`speech::talk`). What a
//! client says is read here: while a piece of its sound is worked on, the rest waits in its socket.

use std::{
    sync::{Arc, PoisonError},
    time::Duration,
};

use bytes::{Bytes, BytesMut};
use http::StatusCode;
use jarvis_contracts::{Json, LIMITS};
use serde_json::{Map, Value, json};
use tokio::{
    io::{AsyncRead, AsyncWrite},
    sync::mpsc,
    task::spawn_blocking,
    time::{Instant, sleep_until, timeout, timeout_at},
};

use super::TEXTS;
use crate::{
    api::{Answer, Api, Asked, Content, Halt, Pieces, SIGN_IN_FIRST, Said, files, places::Kind},
    door::Wanted,
    link::Talk,
    socket::{Gone, NO_TEXT, NORMAL, Socket},
    speech::{self, Ask, Asker},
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
pub(in crate::api) const LONGEST: Duration = seconds(LIMITS.at("audio").at("recording_s"));
pub(in crate::api) const LONGEST_SOUND: usize =
    LIMITS.at("audio").at("recording_s").whole() * SECOND;
/// How much longer than its sound a dictation may take.
const LATE: Duration = seconds(OWN.at("late_s"));
/// How long a client may send nothing.
const IDLE: Duration = seconds(OWN.at("idle_s"));
const WAKE_IDLE: Duration = seconds(WAKE.at("idle_s"));
/// How often a client that waits for the wake word hears that the server is there.
const ALIVE: Duration = seconds(WAKE.at("alive_s"));
/// How long the models may take to open, or to answer a piece of sound.
pub(in crate::api) const ANSWER: Duration = seconds(OWN.at("answer_s"));
/// How long a text may take to be spoken, and then to be sent.
pub(in crate::api) const SPEAKING: Duration = seconds(LIMITS.at("speech").at("speaking_s"));
pub(in crate::api) const SENDING: Duration = seconds(LIMITS.at("speech").at("sending_s"));
/// How the model that finds speech is called.
const FINDER: &str = "silero_vad.onnx";
const SIGNED_OUT: &str = "signed out";
const NO_ANSWER: &str = "stopped listening";
/// How often the sign-in is checked again.
pub(in crate::api) const CHECK: Duration = seconds(OWN.at("check_s"));
const LONGEST_COMMAND: usize = OWN.at("text_bytes").whole();
/// What the wake word is listened for in.
const FRAME: usize = WAKE.at("frame_samples").whole() * 2;
const LONGEST_BURST: usize = WAKE.at("burst_s").whole() * SECOND;
/// With what the client finds speech by itself.
const FINDS_SPEECH: [&str; 4] = LIMITS.at("speech_burst").names();
/// The most sound that is heard at once, of what came while the last was worked on.
const AT_ONCE: usize = 64 * 1024;

pub(in crate::api) const fn seconds(limit: Json) -> Duration {
    Duration::from_secs(limit.whole() as u64)
}

/// What is said when the speech models do not answer. Nothing is handed on then: the same server
/// would let the client wait without end.
pub(in crate::api) fn silent() -> Said {
    let words = TEXTS.at("speech_silent").words();
    Said::error(StatusCode::SERVICE_UNAVAILABLE, words)
}

/// What is said where there is no speech.
fn no_speech() -> Said {
    Said::error(StatusCode::NOT_FOUND, TEXTS.at("no_speech").words())
}

/// What was refused, if it was.
pub(in crate::api) fn refused(answer: &Value) -> anyhow::Result<Option<Said>> {
    let Some(status) = answer.get("status").and_then(Value::as_u64) else {
        return Ok(None);
    };
    let status = StatusCode::from_u16(status.try_into()?)?;
    let words = answer.get("why").and_then(Value::as_str);
    Ok(Some(Said::error(status, words.unwrap_or_default())))
}

/// With what somebody asks, whose sign-in is looked at again while they are answered.
#[derive(Clone)]
pub enum Pass {
    /// The access token of a computer.
    Computer(String),
    /// What is kept of a browser's cookie.
    Browser(String),
}

/// With what a client finds speech by itself.
pub fn finds_speech() -> Value {
    let at = |name| json!(LIMITS.at("speech_burst").at(name).number());
    Value::Object(
        FINDS_SPEECH
            .map(|name| (name.to_owned(), at(name)))
            .into_iter()
            .collect(),
    )
}

impl Api {
    /// Whether a wake word can be listened for here, and how the client finds speech.
    pub(super) fn wake_info(&self, asked: &Asked<'_>, _: &str) -> Answer {
        let said = match &self.speech {
            None => no_speech(),
            Some(speech) => Said::json(StatusCode::OK, &speech.wake_info()),
        };
        Ok(files::shown(asked, said))
    }

    /// The public model with which a client finds speech by itself.
    pub(super) fn vad_model(&self, asked: &Asked<'_>, _: &str) -> Answer {
        let said = match self.speech_finder() {
            Ok(finder) => {
                let name = files::attachment(FINDER);
                let mut said = finder.said();
                said.extra.insert(0, name);
                said
            }
            Err(refused) => refused,
        };
        Ok(files::shown(asked, said))
    }

    /// The model itself, or what is said without it. It is kept here once it was read.
    pub(in crate::api) fn speech_finder(&self) -> Result<Finder, Said> {
        let speech = self.speech.as_deref().ok_or_else(no_speech)?;
        let mut kept = self.finder.lock().unwrap_or_else(PoisonError::into_inner);
        if let Some(finder) = &*kept {
            return Ok(finder.clone());
        }
        let none = || Said::error(StatusCode::NOT_FOUND, TEXTS.at("no_detector").words());
        let (model, digest) = speech.finder().ok_or_else(none)?;
        let finder = Finder {
            digest,
            model: model.into(),
        };
        *kept = Some(finder.clone());
        Ok(finder)
    }

    /// Has the speech models do something for an account, for as long as the talk is kept.
    pub(in crate::api) fn has_speech_do(
        &self,
        request: &str,
        account: &str,
        ask: Ask,
    ) -> anyhow::Result<Talk> {
        let asker = Asker {
            request: request.to_owned(),
            account: account.to_owned(),
        };
        speech::talk(self.speech.as_ref(), asker, ask)
    }
}

/// The public model that finds speech.
#[derive(Clone)]
pub struct Finder {
    digest: String,
    model: Bytes,
}

impl Finder {
    pub(in crate::api) fn said(self) -> Said {
        Said {
            status: StatusCode::OK,
            kind: "application/octet-stream".to_owned(),
            body: self.model.into(),
            extra: vec![
                ("ETag", format!("\"{}\"", self.digest)),
                ("X-Content-SHA256", self.digest),
            ],
            sign_in: None,
        }
    }
}

impl Api {
    /// A text spoken in the voice the account chose. It ends when its computer leaves or is signed
    /// out. With the account.
    pub(in crate::api) async fn speech(
        self: &Arc<Self>,
        wanted: &Wanted,
        body: &[u8],
        request: &str,
    ) -> (Answer, String) {
        let Some(call) = &wanted.call else {
            return (Err(Halt::misplaced()), String::new());
        };
        // One client can ask for many at once, and each takes threads until the account's place is
        // looked at.
        let busy = || {
            let said = Said::error(StatusCode::SERVICE_UNAVAILABLE, TEXTS.at("busy").words());
            Ok(files::shown_to(call, said))
        };
        let Ok(_permit) = self.under_way.try_acquire() else {
            return (busy(), String::new());
        };
        let pass = Pass::Computer(call.bearer.clone());
        let account = match self.stands(&pass, request).await {
            Ok(Ok(account)) => account,
            Ok(Err((said, account))) => return (Ok(files::shown_to(call, said)), account),
            Err(halt) => return (Err(halt), String::new()),
        };
        let Some(_place) = self.places.take(&account, Kind::Speech) else {
            return (busy(), account);
        };
        let said = self.spoken(&pass, body, request, &account).await;
        (said.map(|said| files::shown_to(call, said)), account)
    }

    /// The account whose computer asks, or what it is told and which account it is of.
    pub(super) async fn still_known(
        self: &Arc<Self>,
        bearer: &str,
        request: &str,
    ) -> Result<Result<String, (Said, String)>, Halt> {
        let (api, bearer, request) = (Arc::clone(self), bearer.to_owned(), request.to_owned());
        let known = spawn_blocking(move || api.known(&bearer, &request)).await;
        let known = known??;
        Ok(known.map(|computer| computer.profile))
    }

    /// The account that asks with `pass`, or what is said to who may not ask now and which account
    /// that is.
    pub(in crate::api) async fn stands(
        self: &Arc<Self>,
        pass: &Pass,
        request: &str,
    ) -> Result<Result<String, (Said, String)>, Halt> {
        let session = match pass {
            Pass::Computer(bearer) => return self.still_known(bearer, request).await,
            Pass::Browser(session) => session.clone(),
        };
        let api = Arc::clone(self);
        let known = spawn_blocking(move || {
            let Some(user) = api.browser(&session)? else {
                let said = Said::error(StatusCode::UNAUTHORIZED, SIGN_IN_FIRST);
                return Ok(Err((said, String::new())));
            };
            Ok(match api.refusal(&user)? {
                Some(refused) => Err((refused, user.profile)),
                None => Ok(user.profile),
            })
        });
        known.await?.map_err(|error: anyhow::Error| error.into())
    }

    /// Nothing, or the answer to who may no longer have what `account` asked for.
    pub(in crate::api) async fn still_asks(
        self: &Arc<Self>,
        pass: &Pass,
        request: &str,
        account: &str,
    ) -> Result<(), Answer> {
        match self.stands(pass, request).await {
            Ok(Ok(same)) if same == account => Ok(()),
            Ok(Ok(_)) => Err(Err(Halt(anyhow::anyhow!("another account")))),
            Ok(Err((said, _))) => Err(Ok(said)),
            Err(halt) => Err(Err(halt)),
        }
    }

    /// Whether `account` is still signed in with `pass` and served.
    pub(in crate::api) fn is_here(&self, pass: &Pass, account: &str) -> bool {
        let who = match pass {
            Pass::Computer(bearer) => self.may_use(bearer),
            Pass::Browser(session) => self.browser(session).and_then(|user| {
                let user = user.map(|user| user.profile);
                Ok(match user {
                    Some(user) if self.turns_away(&user)? => None,
                    user => user,
                })
            }),
        };
        matches!(who, Ok(Some(who)) if who == account)
    }

    /// What a computer is told that asks for speech where there is no voice.
    pub(in crate::api) fn without_voice(&self) -> Option<Said> {
        let speech = self.speech.as_ref();
        let has_voice = speech.is_some_and(|speech| speech.has_voice());
        let words = TEXTS.at("no_voice").words();
        (!has_voice).then(|| Said::error(StatusCode::NOT_FOUND, words))
    }

    async fn spoken(
        self: &Arc<Self>,
        pass: &Pass,
        body: &[u8],
        request: &str,
        account: &str,
    ) -> Answer {
        if let Some(said) = self.without_voice() {
            return Ok(said);
        }
        let Ok(body) = serde_json::from_slice::<Map<String, Value>>(body) else {
            return Ok(crate::api::unreadable(SPEECH));
        };
        let words = |name: &str| body.get(name).and_then(Value::as_str).unwrap_or_default();
        let text = words("text");
        if strip(text).is_empty() || text.chars().count() > LONGEST_TEXT {
            let words = TEXTS.at("no_words").words();
            let words = words.replace("{most}", &LONGEST_TEXT.to_string());
            return Ok(Said::error(StatusCode::BAD_REQUEST, &words));
        }
        let begins = async {
            let speaks = Ask::Speak {
                text: strip(text).to_owned(),
                opus: words("format") == "opus",
            };
            let mut talk = self.has_speech_do(request, account, speaks)?;
            let (about, _) = talk.answer().await?;
            anyhow::Ok((talk, about))
        };
        // Whoever was signed out meanwhile gets nothing of it.
        let looks = || self.still_asks(pass, request, account);
        let (talk, about) = match watched(begins, SPEAKING, looks).await {
            Ok(Some(begun)) => begun?,
            Ok(None) => {
                let words = TEXTS.at("unspoken").words();
                return Ok(Said::error(StatusCode::SERVICE_UNAVAILABLE, words));
            }
            Err(answer) => return answer,
        };
        if let Some(said) = refused(&about)? {
            return Ok(said);
        }
        let mut said = recording(talk, &about, Duration::ZERO, ());
        let name = about.get("name").and_then(Value::as_str);
        said.extra.push(files::attachment(name.unwrap_or_default()));
        Ok(said)
    }
}

/// A recording that is passed on as fast as it is taken, for `SENDING` and as much `longer` as that is.
/// What it `keeps` is let go of at its end.
pub(in crate::api) fn recording(
    talk: Talk,
    about: &Value,
    longer: Duration,
    keeps: impl Send + 'static,
) -> Said {
    let kind = about.get("kind").and_then(Value::as_str);
    let size = about.get("size").and_then(Value::as_u64).unwrap_or(0);
    let until = Instant::now() + SENDING + longer;
    let pieces = Pieces {
        size: Some(size),
        taken: passed_on(talk, size, until, keeps),
        until: Some(until),
    };
    Said {
        status: StatusCode::OK,
        kind: kind.unwrap_or_default().to_owned(),
        body: Content::Pieces(pieces.into()),
        extra: Vec::new(),
        sign_in: None,
    }
}

/// What `work` comes to, or nothing when it takes longer than `longest`. `looks` is asked again and
/// again meanwhile, and once more at the end: its error comes first.
pub(in crate::api) async fn watched<T, E, Look>(
    work: impl Future<Output = T>,
    longest: Duration,
    looks: impl Fn() -> Look,
) -> Result<Option<T>, E>
where
    Look: Future<Output = Result<(), E>>,
{
    tokio::pin!(work);
    let ends = Instant::now() + longest;
    loop {
        let done = timeout_at(ends.min(Instant::now() + CHECK), &mut work).await;
        looks().await?;
        match done {
            Ok(done) => return Ok(Some(done)),
            Err(_) if Instant::now() < ends => {}
            Err(_) => return Ok(None),
        }
    }
}

/// Passes `size` bytes on as fast as they are taken, so that little of them is held here. The talk,
/// and with it the account's one place, ends before the last of them is sent, or when nobody takes
/// more: who has all of a reply may ask for the next one.
fn passed_on(
    mut talk: Talk,
    size: u64,
    until: Instant,
    keeps: impl Send + 'static,
) -> mpsc::Receiver<Bytes> {
    let (pieces, taken) = mpsc::channel(1);
    tokio::spawn(async move {
        let passes = async {
            let mut left = size;
            loop {
                // Room for a piece is there once the one before it was taken.
                let room = pieces.reserve().await.ok()?;
                if left == 0 {
                    return Some((room, Bytes::new()));
                }
                let (_, piece) = talk.answer().await.ok()?;
                left = left.checked_sub(piece.len() as u64)?;
                match left {
                    _ if piece.is_empty() => return None,
                    0 => return Some((room, piece)),
                    _ => room.send(piece),
                }
            }
        };
        let last = tokio::select! {
            last = passes => last,
            () = pieces.closed() => None,
            () = sleep_until(until) => None,
        };
        talk.over().await;
        drop(keeps);
        let Some((room, last)) = last else {
            return; // without its last word the reply ends as a broken one
        };
        let is_empty = last.is_empty();
        room.send(last);
        if !is_empty {
            let _ = timeout_at(until, pieces.send(Bytes::new())).await;
        }
    });
    taken
}

/// Who is listened to, on a computer or on the page.
pub struct Speaker {
    pub api: Arc<Api>,
    pub pass: Pass,
    pub request: String,
    pub account: String,
}

/// A socket on which somebody is listened to.
pub struct Voice {
    speaker: Speaker,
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

/// The talk ended without a word: there is nothing to say.
impl From<anyhow::Error> for Stop {
    fn from(_: anyhow::Error) -> Self {
        Self::Gone
    }
}

impl Speaker {
    /// What listens here, or what is said when nothing does.
    pub async fn voice(
        self,
        waits_for_its_name: bool,
        query: &str,
    ) -> Result<Voice, Result<Said, Halt>> {
        let talk = if waits_for_its_name {
            self.talk(Ask::WakeEar).await
        } else {
            self.dictation(query == "request=1").await
        };
        // It may have been signed out while the models were loaded.
        let same = self
            .api
            .still_asks(&self.pass, &self.request, &self.account);
        same.await?;
        match talk {
            Ok(Ok(talk)) => Ok(Voice {
                speaker: self,
                talk,
                waits_for_its_name,
            }),
            Ok(Err(said)) => Err(Ok(said)),
            Err(_) => Err(Ok(silent())),
        }
    }

    async fn dictation(&self, ends_by_itself: bool) -> anyhow::Result<Result<Talk, Said>> {
        self.talk(Ask::Dictation {
            ends_by_itself,
            // The page names the kept recording when it sends the request. A computer sends only the
            // words.
            keeps: matches!(self.pass, Pass::Browser(_)),
        })
        .await
    }

    async fn talk(&self, ask: Ask) -> anyhow::Result<Result<Talk, Said>> {
        let begins = async {
            let mut talk = self.api.has_speech_do(&self.request, &self.account, ask)?;
            let (first, _) = talk.answer().await?;
            anyhow::Ok((talk, first))
        };
        let Ok(begun) = timeout(ANSWER, begins).await else {
            return Ok(Err(silent()));
        };
        let (talk, first) = begun?;
        Ok(refused(&first)?.map_or(Ok(talk), Err))
    }

    /// Whether its account may still use Jarvis from here.
    fn is_signed_in(&self) -> bool {
        self.api.is_here(&self.pass, &self.account)
    }
}

impl Voice {
    /// Listens until the client leaves, or has been told all.
    pub async fn serve<S>(self, client: Socket<S>)
    where
        S: AsyncRead + AsyncWrite + Unpin + Send,
    {
        let Self {
            speaker,
            talk,
            waits_for_its_name,
        } = self;
        let speaker = Arc::new(speaker);
        let same = Arc::clone(&speaker);
        let mut client = Client::new(client, move || same.is_signed_in());
        let stop = if waits_for_its_name {
            client.wait_for_its_name(&speaker, talk).await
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
#[derive(Clone, Copy, Debug, PartialEq)]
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
    /// What came after that, when it is sound.
    after: Option<Result<Heard, Stop>>,
    /// What was asked for in the dictation that is over, until its last words are told.
    over: Option<Asks>,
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
            after: None,
            over: None,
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
                self.look().await?;
            }
            if let Some(next) = self.next.take() {
                self.next = self.after.take();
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

    /// Whether it is still signed in: an error when not.
    async fn look(&mut self) -> Result<(), Stop> {
        let is_signed_in = Arc::clone(&self.is_signed_in);
        if !matches!(spawn_blocking(move || is_signed_in()).await, Ok(true)) {
            return Err(Stop::Because(SIGNED_OUT));
        }
        self.check = Instant::now() + CHECK;
        Ok(())
    }

    /// Whether nobody will ask for what came: what a client still sends of a dictation that is over.
    /// It is let go of, so that a client that leaves is seen.
    fn is_for_nobody(&self, heard: &Heard) -> bool {
        match (heard, self.over) {
            (_, None) => false,
            (Heard::Command(command), Some(Asks::AfterTheWakeWord)) => command.is_empty(),
            _ => true, // the next sound to listen to comes in a burst, which is announced
        }
    }

    /// Keeps what came while the models were asked, for `hear` to tell.
    fn keep(&mut self, heard: Heard) {
        if self.next.is_none() && self.is_for_nobody(&heard) {
            return;
        }
        if let (Some(Ok(Heard::Sound(sound))), Heard::Sound(more)) = (&mut self.next, &heard) {
            sound.extend_from_slice(more);
        } else if self.next.is_none() {
            self.next = Some(Ok(heard));
        } else {
            self.after = Some(Ok(heard));
        }
    }

    /// What the models say to `words` and `sound`, unless that takes longer than `longest`, or the
    /// client leaves or is signed out first. Of what it says meanwhile a little is kept.
    async fn asked(
        &mut self,
        talk: &mut Talk,
        words: Value,
        sound: &[u8],
        longest: Duration,
    ) -> Result<Value, Stop> {
        while let Some(Ok(heard)) = &self.next
            && self.is_for_nobody(heard)
        {
            self.next = self.after.take();
        }
        if matches!(&self.next, Some(Err(_))) {
            self.next.take().transpose()?; // it left, or broke the rules
        }
        let ends = Instant::now() + longest;
        let answers = async {
            talk.say(words, sound).await?;
            Ok::<_, anyhow::Error>(talk.answer().await?.0)
        };
        tokio::pin!(answers);
        loop {
            let has_room = match &self.next {
                None => true,
                Some(Ok(Heard::Sound(sound))) => self.after.is_none() && sound.len() < AT_ONCE,
                Some(_) => false,
            };
            let heard = tokio::select! {
                biased;
                answer = &mut answers => return Ok(answer?),
                heard = piece(&mut self.socket, &mut self.text), if has_room => Some(heard),
                () = sleep_until(ends.min(self.check)) => None,
            };
            if let Some(heard) = heard {
                self.keep(heard?);
            }
            if Instant::now() >= ends {
                return Err(Stop::Because(NO_ANSWER));
            }
            if Instant::now() >= self.check {
                self.look().await?;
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
    async fn wait_for_its_name(&mut self, speaker: &Speaker, mut ear: Talk) -> Stop {
        loop {
            let rest = match self.waited(&mut ear).await {
                Ok(rest) => rest,
                Err(stop) => {
                    ear.over().await;
                    return stop;
                }
            };
            let said = match speaker.dictation(true).await {
                Ok(Ok(talk)) => self.dictate(talk, rest, Asks::AfterTheWakeWord).await,
                Ok(Err(refused)) => {
                    self.say(&json!({"type": "error", "error": refused.words()}));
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
        self.say(&json!({"type": "ready", "mode": "wake", "vad": finds_speech()}));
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
                    let heard = self.asked(ear, json!({}), &whole, ANSWER).await?;
                    if let Some(error) = heard.get("error") {
                        self.say(&json!({"type": "error", "error": error}));
                        return Err(Stop::Because("stopped listening"));
                    }
                    if let Some(frame) = heard.get("frame").and_then(Value::as_u64) {
                        self.look().await?;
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
                self.over = Some(asks);
                let last = self.asked(&mut talk, json!({"end": true}), &rest, LATE);
                let last = last.await?;
                self.over = None;
                self.look().await?;
                match (last.get("final"), last.get("error")) {
                    (Some(words), _) => {
                        let clip = last.get("clip").and_then(Value::as_str).unwrap_or_default();
                        json!({"type": "final", "text": words, "clip": clip})
                    }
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
                let heard = self.asked(talk, json!({}), &sound, ANSWER).await?;
                sound.clear();
                if let Some(error) = heard.get("error") {
                    return Ok(End::Failed(error.clone()));
                }
                let words = heard.get("words").and_then(Value::as_str);
                if let Some(words) = words.filter(|words| !words.is_empty() && *words != shown) {
                    self.look().await?;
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

    #[tokio::test]
    async fn who_has_all_of_a_reply_may_ask_for_the_next_one() {
        let (ours, theirs) = tokio::net::UnixStream::pair().unwrap();
        let mut speech = Talk::from(theirs);
        tokio::spawn(async move {
            for piece in [&[1; 3][..], &[2; 2]] {
                speech.say(json!({}), piece).await.unwrap();
            }
            let _ = speech.answer().await; // the end of the talk
        });
        let place = Arc::new(());
        let until = Instant::now() + SENDING;
        let mut taken = passed_on(Talk::from(ours), 5, until, Arc::clone(&place));
        assert_eq!(taken.recv().await.unwrap()[..], [1; 3]);
        assert_eq!(Arc::strong_count(&place), 2);
        assert_eq!(taken.recv().await.unwrap()[..], [2; 2]);
        assert_eq!(Arc::strong_count(&place), 1);
        assert!(taken.recv().await.unwrap().is_empty());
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
            let (talk, python) = Talk::pair().unwrap();
            let python = tokio::spawn(hears_nothing(python));
            page.write_all(&frame(2, &[1; 500])).await.unwrap();
            let began = Instant::now();
            let ended = listened.dictate(talk, BytesMut::from("ab"), asks).await;
            assert_eq!(ended, ends);
            // The clock of the test goes on to the next look while an answer is still in its socket, and
            // there are up to three.
            let took = began.elapsed();
            assert!(
                (IDLE..IDLE + CHECK * 4).contains(&took),
                "{took:?} {asks:?}"
            );
            assert_eq!(python.await.unwrap(), 502);
            let told = told(page, listened).await;
            assert_eq!(told.contains("all of it"), ends.is_ok(), "{told:?}");
        }
    }

    #[tokio::test(start_paused = true)]
    async fn a_dictation_ends_at_its_longest_sound_and_its_longest_time() {
        let (mut listened, mut page, _) = client();
        let (talk, python) = Talk::pair().unwrap();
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
        let (talk, python) = Talk::pair().unwrap();
        tokio::spawn(hears_nothing(python));
        let sends = tokio::spawn(async move {
            while page.write_all(&frame(1, b"{}")).await.is_ok() {
                tokio::time::sleep(IDLE / 2).await;
            }
        });
        let began = Instant::now();
        let ended = listened.dictate(talk, BytesMut::new(), Asks::Page).await;
        assert_eq!(ended, Ok(()));
        let longest = LONGEST + LATE; // looked at every `CHECK`
        assert!((longest..=longest + CHECK).contains(&began.elapsed()));
        drop(listened);
        sends.await.unwrap();
    }

    #[tokio::test(start_paused = true)]
    async fn who_waits_for_its_name_hears_that_the_server_is_there() {
        let (mut listened, mut computer, _) = client();
        let (mut ear, _python) = Talk::pair().unwrap();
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
        let (mut ear, _python) = Talk::pair().unwrap();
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

    #[tokio::test(start_paused = true)]
    async fn models_that_do_not_answer_are_given_up() {
        let burst = [
            frame(1, br#"{"type": "burst_start"}"#),
            frame(2, &[1; FRAME]),
        ]
        .concat();
        let sound = frame(2, &[1; 500]);
        let stop = frame(1, br#"{"type": "stop"}"#);
        for (says, wakes, longest) in [
            (burst, true, ANSWER),
            (sound, false, ANSWER),
            (stop, false, LATE),
        ] {
            let (mut listened, mut computer, _) = client();
            let (mut talk, _python) = Talk::pair().unwrap();
            computer.write_all(&says).await.unwrap();
            let began = Instant::now();
            let ended = if wakes {
                listened.waited(&mut talk).await.map(drop)
            } else {
                listened.dictate(talk, BytesMut::new(), Asks::Page).await
            };
            assert_eq!(ended, Err(Stop::Because(NO_ANSWER)));
            assert_eq!(began.elapsed().as_secs(), longest.as_secs());
        }
    }

    #[tokio::test(start_paused = true)]
    async fn a_voice_that_does_not_answer_is_given_up_and_who_is_signed_out_hears_first() {
        let (mut talk, mut python) = Talk::pair().unwrap();
        let began = Instant::now();
        let done = watched(talk.answer(), SPEAKING, || async { Ok::<_, ()>(()) }).await;
        assert!(matches!(done, Ok(None)));
        assert_eq!(began.elapsed().as_secs(), SPEAKING.as_secs());

        let looks = || async {
            if began.elapsed() < SPEAKING + CHECK * 3 {
                Ok(())
            } else {
                Err("signed out")
            }
        };
        let done = watched(talk.answer(), SPEAKING, looks).await;
        assert_eq!(done.err(), Some("signed out"));
        assert_eq!(began.elapsed().as_secs(), (SPEAKING + CHECK * 3).as_secs());

        python.say(json!({}), b"private").await.unwrap();
        let done = watched(talk.answer(), SPEAKING, looks).await;
        assert_eq!(done.err(), Some("signed out"));
    }

    #[tokio::test(start_paused = true)]
    async fn a_client_that_leaves_or_is_signed_out_waits_for_no_model() {
        let (mut listened, mut computer, _) = client();
        let (mut talk, _python) = Talk::pair().unwrap();
        computer.write_all(&frame(2, &[1; 500])).await.unwrap(); // it is read, and then its end
        drop(computer);
        let ended = listened.asked(&mut talk, json!({}), b"", ANSWER).await;
        assert_eq!(ended, Err(Stop::Gone));

        let (mut listened, _computer, is_signed_in) = client();
        let (mut talk, _python) = Talk::pair().unwrap();
        is_signed_in.store(false, Ordering::Relaxed);
        let began = Instant::now();
        let ended = listened.asked(&mut talk, json!({}), b"", ANSWER).await;
        assert_eq!(ended, Err(Stop::Because(SIGNED_OUT)));
        assert_eq!(began.elapsed().as_secs(), CHECK.as_secs());
    }

    #[tokio::test(start_paused = true)]
    async fn a_client_that_leaves_before_its_last_words_waits_for_none() {
        let sound = frame(2, &[1; 500]);
        let much = frame(2, &[1; 1000]).repeat(AT_ONCE / 200);
        let stop = frame(1, br#"{"type": "stop"}"#);
        let nothing = frame(1, b"{}");
        for (says, asks) in [
            (sound.clone(), Asks::Page),
            (sound.clone(), Asks::AfterTheWakeWord),
            ([sound.clone(), much.clone()].concat(), Asks::Page),
            ([sound.clone(), much].concat(), Asks::AfterTheWakeWord),
            ([sound, nothing.clone()].concat(), Asks::AfterTheWakeWord),
            ([stop.clone(), stop, nothing].concat(), Asks::Page),
        ] {
            let (mut listened, mut page, _) = client();
            let (talk, mut python) = Talk::pair().unwrap();
            page.write_all(&says).await.unwrap();
            page.shutdown().await.unwrap(); // what is written to one that left fails only later
            let python = tokio::spawn(async move {
                while !python.answer().await.unwrap().0["end"].is_boolean() {
                    let answer = json!({"words": "", "ended": true});
                    python.say(answer, &[]).await.unwrap();
                }
                python // it never tells the last words
            });
            let began = Instant::now();
            let ended = listened.dictate(talk, BytesMut::new(), asks).await;
            assert_eq!(ended, Err(Stop::Gone), "{asks:?}, {} bytes", says.len());
            assert!(began.elapsed() < CHECK);
            python.abort();
        }
    }

    #[tokio::test(start_paused = true)]
    async fn what_is_said_after_a_request_waits_for_its_last_words() {
        let (mut listened, mut page, _) = client();
        let (talk, mut python) = Talk::pair().unwrap();
        for says in [
            frame(2, &[1; 500]),
            frame(2, &[2; 500]),
            frame(1, br#"{"type": "burst_start"}"#),
            frame(2, b"ab"),
            frame(1, br#"{"type": "stop"}"#),
        ] {
            page.write_all(&says).await.unwrap();
        }
        let python = tokio::spawn(async move {
            while !python.answer().await.unwrap().0["end"].is_boolean() {
                tokio::time::sleep(CHECK / 10).await;
                let answer = json!({"words": "", "ended": true});
                python.say(answer, &[]).await.unwrap();
            }
            tokio::time::sleep(CHECK / 10).await;
            python.say(json!({"final": "all"}), &[]).await.unwrap();
        });
        let asks = Asks::AfterTheWakeWord;
        let ended = listened.dictate(talk, BytesMut::new(), asks).await;
        assert_eq!(ended, Ok(()));
        python.await.unwrap();
        let until = Instant::now() + IDLE;
        let next = listened.hear(until).await;
        assert!(matches!(next, Ok(Heard::Command(command)) if command == "burst_start"));
        let next = listened.hear(until).await;
        assert!(matches!(next, Ok(Heard::Sound(sound)) if &sound[..] == b"ab"));
        let next = listened.hear(until).await;
        assert!(matches!(next, Ok(Heard::Command(command)) if command == "stop"));
    }

    #[tokio::test(start_paused = true)]
    async fn who_was_signed_out_since_the_last_look_is_told_nothing_that_was_heard() {
        for (answer, wakes) in [
            (json!({"words": "private"}), false),
            (json!({"final": "private"}), false),
            (json!({"frame": 0, "phrase": "private"}), true),
        ] {
            let (mut listened, mut computer, is_signed_in) = client();
            let (mut talk, mut python) = Talk::pair().unwrap();
            let says = if wakes {
                [
                    frame(1, br#"{"type": "burst_start"}"#),
                    frame(2, &[1; FRAME]),
                ]
                .concat()
            } else if answer.get("final").is_some() {
                frame(1, br#"{"type": "stop"}"#)
            } else {
                frame(2, &[1; 500])
            };
            computer.write_all(&says).await.unwrap();
            let python = tokio::spawn(async move {
                python.answer().await.unwrap();
                is_signed_in.store(false, Ordering::Relaxed);
                python.say(answer, &[]).await.unwrap();
                python
            });
            let ended = if wakes {
                listened.waited(&mut talk).await.map(drop)
            } else {
                listened.dictate(talk, BytesMut::new(), Asks::Page).await
            };
            assert_eq!(ended, Err(Stop::Because(SIGNED_OUT)));
            drop(python.await.unwrap());
            listened.socket.flush().await.unwrap();
            assert!(!told(computer, listened).await.contains("private"));
        }
    }

    #[tokio::test]
    async fn what_comes_while_the_models_work_is_heard_after_it_in_its_order() {
        let (mut listened, mut computer, _) = client();
        let (mut talk, mut python) = Talk::pair().unwrap();
        for says in [
            frame(2, b"ab"),
            frame(2, b"cd"),
            frame(1, br#"{"type": "stop"}"#),
        ] {
            computer.write_all(&says).await.unwrap();
        }
        let answers = tokio::spawn(async move {
            python.answer().await.unwrap();
            tokio::time::sleep(Duration::from_millis(50)).await;
            python.say(json!({"words": ""}), &[]).await.unwrap();
            python
        });
        listened
            .asked(&mut talk, json!({}), b"", ANSWER)
            .await
            .unwrap();
        let until = Instant::now() + IDLE;
        let Ok(Heard::Sound(sound)) = listened.hear(until).await else {
            panic!("the sound is first");
        };
        assert_eq!(&sound[..], b"abcd");
        let next = listened.hear(until).await;
        assert!(matches!(next, Ok(Heard::Command(command)) if command == "stop"));
        drop(answers.await.unwrap());
    }

    #[tokio::test(start_paused = true)]
    async fn a_reply_that_nobody_takes_ends_with_its_time() {
        let (talk, mut python) = Talk::pair().unwrap();
        let until = Instant::now() + SENDING;
        let mut taken = passed_on(talk, 9, until, ());
        python.say(json!({}), b"abc").await.unwrap();
        python.say(json!({}), b"def").await.unwrap();
        python.say(json!({}), b"ghi").await.unwrap();
        assert_eq!(taken.recv().await.unwrap(), "abc");
        assert!(python.answer().await.is_err(), "the talk is over");
        assert!(Instant::now() >= until);
        let mut rest = Vec::new();
        while let Some(piece) = taken.recv().await {
            rest.push(piece);
        }
        assert!(
            rest.iter().all(|piece| !piece.is_empty()),
            "it was not whole: {rest:?}"
        );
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
