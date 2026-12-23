//! The page's own voice: `/api/speak`, `/api/transcribe`, `/api/voice-preview`, what listens to it,
//! and what it finds speech with.
//!
//! What it has in common with a computer's voice is in `gateway::voice`. Here it is asked with the
//! page's cookie, a recording is kept until its request is sent, and a saved reply is read aloud,
//! also while it is still being written.

use std::{sync::Arc, time::Duration};

use bytes::Bytes;
use http::StatusCode;
use jarvis_contracts::{Json, LIMITS, TEXTS};
use jarvis_program::pyjson;
use serde_json::{Map, Value, json};
use tokio::{
    sync::mpsc,
    task::spawn_blocking,
    time::{Instant, sleep, timeout, timeout_at},
};

use super::{
    Answer, Api, Asked, Content, Halt, LARGEST_BODY, Pieces, SESSION_COOKIE, SIGN_IN_FIRST, Said,
    Turned, chats, cookie,
    gateway::{
        self, Opened,
        voice::{
            ANSWER, CHECK, LONGEST, LONGEST_SOUND, Pass, SENDING, SPEAKING, Speaker, finds_speech,
            recording, refused, seconds, silent, watched,
        },
    },
    places::{Kind, Place as Turn},
    room::Place,
};
use crate::{
    door::{Call, Wanted},
    link::{Question, Talk},
    query::Query,
    store::{access::Identity, chats::Which, hashed},
};

const SPEAK: &str = "/api/speak";
const TRANSCRIBE: &str = "/api/transcribe";
const SAMPLE: &str = "/api/voice-preview";
const LISTEN: &str = "/api/listen";
const WAKE_LISTEN: &str = "/api/wake-listen";
const SAID: Json = TEXTS.at("voice");
/// A recording of the longest length, with the head of its file.
pub const LARGEST: usize = LONGEST_SOUND + 44;
/// How long a reply that is still being written may keep who hears it waiting for its next words, and
/// how long these then take to be spoken.
const NEXT: Duration = seconds(LIMITS.at("speech").at("streamed_s")).saturating_add(SPEAKING);
/// Bytes a second that the slowest page still takes.
const SLOWEST: usize = 16 * 1024;
const EVENTS: &str = "application/x-ndjson; charset=utf-8";

fn no(status: StatusCode, name: &str) -> Said {
    Said::error(status, SAID.at(name).words())
}

/// How much longer than `SENDING` a page may take for `bytes`.
fn longer(bytes: u64) -> Duration {
    Duration::from_secs(bytes / SLOWEST as u64)
}

/// Whether it is asked for a WebSocket.
pub fn is_socket(path: &str) -> bool {
    matches!(path, LISTEN | WAKE_LISTEN)
}

/// Whether `path` takes a recording as it is, and not JSON.
pub fn is_recording(path: &str) -> bool {
    path == TRANSCRIBE
}

/// Whether it is work of the speech models, which ends when the page leaves.
pub fn is_work(path: &str) -> bool {
    matches!(path, SPEAK | TRANSCRIBE | SAMPLE)
}

/// What is said to a recording that takes too long to come.
pub fn too_slow() -> Said {
    no(StatusCode::REQUEST_TIMEOUT, "slow")
}

/// Who asks, for what the page has the models do.
struct Listener<'a> {
    pass: Pass,
    request: &'a str,
    account: String,
}

fn pass(wanted: &Wanted, call: &Call) -> Pass {
    let cookies = call.cookies.as_deref().unwrap_or_default();
    Pass::Browser(match cookie(cookies, SESSION_COOKIE, wanted.secure) {
        "" => String::new(),
        token => hashed(token),
    })
}

/// Which reply the page names, and nothing when it names none.
fn which(body: &Map<String, Value>) -> Option<(&str, Which)> {
    let key = body.get("chat")?.as_str().filter(|key| chats::is_id(key))?;
    let which = match body.get("request") {
        Some(request) => Which::OfRequest(request.as_str()?.to_owned()),
        None => Which::Turn(body.get("turn")?.as_u64()?.try_into().ok()?),
    };
    Some((key, which))
}

impl Api {
    pub(super) fn wake(&self, _: &Asked<'_>, _: &Identity) -> Answer {
        let Ok(info) = self.ask(Question::WakeInfo) else {
            return Ok(silent());
        };
        let info = match refused(&info)? {
            Some(_) => json!({"available": false, "phrases": [], "vad": finds_speech()}),
            None => info,
        };
        Ok(Said::json(StatusCode::OK, &info))
    }

    pub(super) fn vad(&self, asked: &Asked<'_>, user: &Identity) -> Answer {
        Ok(match self.speech_finder(asked.request, &user.profile) {
            Ok(Ok(finder)) => finder.said(),
            Ok(Err(said)) if said.status == StatusCode::NOT_FOUND => {
                no(StatusCode::NOT_FOUND, "no_detector")
            }
            Ok(Err(said)) => said,
            Err(_) => silent(),
        })
    }

    /// What is said to who asks for a socket without a plain handshake.
    pub(super) fn no_socket(&self, asked: &Asked<'_>) -> Answer {
        if !asked.call.is_ours {
            return Ok(no(StatusCode::FORBIDDEN, "elsewhere"));
        }
        let Some(user) = self.identity(asked)? else {
            return Ok(Said::error(StatusCode::UNAUTHORIZED, SIGN_IN_FIRST));
        };
        if let Some(refused) = self.refusal(&user)? {
            return Ok(refused);
        }
        let Ok(info) = self.ask(Question::WakeInfo) else {
            return Ok(silent());
        };
        if refused(&info)?.is_some() {
            return Ok(no(StatusCode::NOT_FOUND, "none"));
        }
        let is_wake = asked.wanted.path == WAKE_LISTEN;
        let words = if is_wake { "wake_socket" } else { "socket" };
        Ok(no(StatusCode::BAD_REQUEST, words))
    }

    /// Lets the page have a socket, or says why not. With the account.
    pub(super) async fn open_for_page(
        self: &Arc<Self>,
        wanted: &Wanted,
        request: String,
    ) -> (Result<Opened, Result<Said, Halt>>, String) {
        let Some(call) = &wanted.call else {
            return (Err(Err(Halt::HandOn)), String::new());
        };
        // A WebSocket is not held to CORS: the origin is checked here, before the session.
        if !call.is_ours {
            return (
                Err(Ok(no(StatusCode::FORBIDDEN, "elsewhere"))),
                String::new(),
            );
        }
        let pass = pass(wanted, call);
        let account = match self.stands(&pass, &request).await {
            Ok(Ok(account)) => account,
            Ok(Err((said, account))) => return (Err(Ok(said)), account),
            Err(halt) => return (Err(Err(halt)), String::new()),
        };
        let speaker = Speaker {
            api: Arc::clone(self),
            pass,
            request,
            account: account.clone(),
        };
        let voice = speaker.voice(wanted.path == WAKE_LISTEN, &call.query).await;
        let opened = voice.map(Opened::Voice).map_err(|refused| match refused {
            Ok(said) if said.status == StatusCode::NOT_FOUND => {
                Ok(no(StatusCode::NOT_FOUND, "none"))
            }
            refused => refused,
        });
        (opened, account)
    }

    /// A place for a recording of `length` bytes, or what its sender is told instead.
    pub(super) fn takes_recording(
        self: &Arc<Self>,
        wanted: &Wanted,
        length: usize,
    ) -> Result<Place, Turned> {
        let call = wanted.call.as_deref().ok_or(Halt::HandOn)?;
        let Pass::Browser(session) = pass(wanted, call) else {
            return Err(Turned::HandOn);
        };
        let turned = |said: Said, account: &str| Turned::Said(said.into(), account.to_owned());
        let Some(user) = self.browser(&session)? else {
            let said = Said::error(StatusCode::UNAUTHORIZED, SIGN_IN_FIRST);
            return Err(turned(said, ""));
        };
        let account = &user.profile;
        if let Some(refused) = self.refusal(&user)? {
            return Err(turned(refused, account));
        }
        let Ok(info) = self.ask(Question::WakeInfo) else {
            return Err(turned(silent(), account));
        };
        if refused(&info)?.is_some() {
            return Err(turned(no(StatusCode::NOT_FOUND, "none"), account));
        }
        if call.kind != "audio/wav" || !(1..=LARGEST).contains(&length) {
            return Err(turned(no(StatusCode::BAD_REQUEST, "length"), account));
        }
        if length <= LARGEST_BODY {
            return Ok(Place::default());
        }
        let place = self.room.files.enter(account.clone(), user.owner);
        place.ok_or_else(|| Turned::NoRoom(account.clone()))
    }

    /// What the page has the speech models do. It ends when the page leaves. With the account.
    pub(super) async fn voice_of_page(
        self: &Arc<Self>,
        wanted: &Wanted,
        body: Bytes,
        request: &str,
    ) -> (Answer, String) {
        let Some(call) = &wanted.call else {
            return (Err(Halt::HandOn), String::new());
        };
        // As in every request of the page that sends JSON, that is looked at first.
        let said: Map<String, Value> = match &wanted.path[..] {
            SPEAK => match serde_json::from_slice(&body) {
                Ok(said) => said,
                Err(_) => return (Ok(super::unreadable(SPEAK)), String::new()),
            },
            _ => Map::new(),
        };
        let Ok(_permit) = self.under_way.try_acquire() else {
            return (Ok(busy()), String::new());
        };
        let pass = pass(wanted, call);
        let account = match self.stands(&pass, request).await {
            Ok(Ok(account)) => account,
            Ok(Err((said, account))) => return (Ok(said), account),
            Err(halt) => return (Err(halt), String::new()),
        };
        let who = Listener {
            pass,
            request,
            account: account.clone(),
        };
        let answer = match &wanted.path[..] {
            TRANSCRIBE => self.transcribed(&who, body).await,
            path => match self.places.take(&account, Kind::SpeechOfPage) {
                None => Ok(busy()),
                Some(turn) if path == SPEAK => self.read_aloud(who, &said, turn).await,
                Some(turn) => self.sample(&who, &call.query, turn).await,
            },
        };
        (answer, account)
    }

    async fn transcribed(self: &Arc<Self>, who: &Listener<'_>, body: Bytes) -> Answer {
        let work = async {
            let hears = Question::Hear {
                request: who.request,
                profile: &who.account,
            };
            let mut talk = self.link.talk(hears).await?;
            // Without speech it says so and reads nothing.
            let _ = talk.give(&body).await;
            drop(body);
            anyhow::Ok(talk.answer().await?.0)
        };
        let looks = || self.still_asks(&who.pass, who.request, &who.account);
        let heard = match watched(work, LONGEST, looks).await {
            Ok(Some(Ok(heard))) => heard,
            Ok(_) => return Ok(silent()),
            Err(answer) => return answer,
        };
        Ok(refused(&heard)?.unwrap_or_else(|| {
            let body = json!({"text": heard.get("text"), "clip": heard.get("clip")});
            Said::json(StatusCode::OK, &body)
        }))
    }

    async fn sample(self: &Arc<Self>, who: &Listener<'_>, query: &str, turn: Turn) -> Answer {
        let query = Query::read(query, 4);
        let Some(voice) = query.as_ref().and_then(|query| query.only("voice")) else {
            let Some(info) = self.link.ask(Question::WakeInfo).await else {
                return Ok(silent());
            };
            let info = serde_json::from_slice(&info).map_err(anyhow::Error::from)?;
            return Ok(match refused(&info)? {
                Some(_) => no(StatusCode::NOT_FOUND, "no_samples"),
                None => no(StatusCode::BAD_REQUEST, "choose"),
            });
        };
        let begins = async {
            let mut talk = self
                .link
                .talk(Question::Sample {
                    request: who.request,
                    profile: &who.account,
                    voice,
                })
                .await?;
            let (about, _) = talk.answer().await?;
            anyhow::Ok((talk, about))
        };
        self.sound(who, begins, SPEAKING, turn).await
    }

    /// The recording that `begins` gives, or why there is none.
    async fn sound(
        self: &Arc<Self>,
        who: &Listener<'_>,
        begins: impl Future<Output = anyhow::Result<(Talk, Value)>>,
        longest: Duration,
        turn: Turn,
    ) -> Answer {
        let looks = || self.still_asks(&who.pass, who.request, &who.account);
        let (talk, about) = match watched(begins, longest, looks).await {
            Ok(Some(Ok(begun))) => begun,
            Ok(_) => return Ok(silent()),
            Err(answer) => return answer,
        };
        if let Some(said) = refused(&about)? {
            return Ok(said);
        }
        let size = about.get("size").and_then(Value::as_u64).unwrap_or(0);
        Ok(recording(talk, &about, longer(size), turn))
    }

    /// Reads a saved reply aloud, as the page's events or as one recording.
    async fn read_aloud(
        self: &Arc<Self>,
        who: Listener<'_>,
        body: &Map<String, Value>,
        turn: Turn,
    ) -> Answer {
        let missing = || Ok(no(StatusCode::NOT_FOUND, "no_reply"));
        let Some((key, which)) = which(body) else {
            return missing();
        };
        let (api, key, account) = (Arc::clone(self), key.to_owned(), who.account.clone());
        let found =
            spawn_blocking(move || api.chats.of(&account).reply(&key, &which, &api.shown)).await;
        let Some((text, session)) = found.map_err(|_| Halt::HandOn)?? else {
            return missing();
        };
        let streams = body.get("stream") == Some(&true.into());
        let format = body.get("audio").map_or(Some("wav"), Value::as_str);
        let opens = async {
            let mut talk = self
                .link
                .talk(Question::Reply {
                    request: who.request,
                    profile: &who.account,
                    session: &session,
                    streams,
                    opus: format == Some("opus"),
                })
                .await?;
            let (ready, _) = talk.answer().await?;
            anyhow::Ok((talk, ready))
        };
        let Ok(Ok((mut talk, ready))) = timeout(ANSWER, opens).await else {
            return Ok(silent());
        };
        if let Some(said) = refused(&ready)? {
            return Ok(said);
        }
        if !streams {
            let begins = async move {
                talk.give(text.as_bytes()).await?;
                let (about, _) = talk.answer().await?;
                Ok((talk, about))
            };
            return self.sound(&who, begins, NEXT, turn).await;
        }
        if !matches!(format, Some("wav" | "opus")) {
            return Ok(no(StatusCode::BAD_REQUEST, "format"));
        }
        let (pieces, taken) = mpsc::channel(1);
        let (api, pass, account) = (Arc::clone(self), who.pass, who.account);
        tokio::spawn(async move {
            let is_here = move || api.is_here(&pass, &account);
            tokio::select! {
                () = events(&mut talk, &text, &pieces, is_here) => {}
                () = pieces.closed() => {}
            }
            drop(pieces); // without its last word the reply ends as a broken one
            talk.over().await;
            drop(turn);
        });
        let pieces = Pieces {
            size: None,
            taken,
            until: None, // each event has its own time
        };
        Ok(Said {
            status: StatusCode::OK,
            kind: EVENTS.to_owned(),
            body: Content::Pieces(pieces.into()),
            extra: Vec::new(),
            sign_in: None,
        })
    }
}

/// Passes on what is spoken of `text` until all is said, or who listens may no longer.
async fn events(
    talk: &mut Talk,
    text: &str,
    pieces: &mpsc::Sender<Bytes>,
    is_here: impl Fn() -> bool + Clone + Send + 'static,
) {
    let spoken = spoken(talk, text, pieces);
    tokio::pin!(spoken);
    loop {
        tokio::select! {
            biased; // what comes at the moment of a look waits for it
            () = sleep(CHECK) => {
                if !matches!(spawn_blocking(is_here.clone()).await, Ok(true)) {
                    return;
                }
            }
            () = &mut spoken => return,
        }
    }
}

/// Passes on what is spoken of `text`, event by event, as fast as the page takes it. When it ends early
/// what was sent has no last word.
async fn spoken(talk: &mut Talk, text: &str, pieces: &mpsc::Sender<Bytes>) {
    // The last word waits for what was sent before it.
    let ends = async || {
        let _ = timeout(SENDING, pieces.send(Bytes::new())).await;
    };
    let fails = async || {
        let mut event = pyjson::dumps(&json!({
            "type": "error", "error": SAID.at("unspoken").words(),
        }));
        event.push('\n');
        if let Ok(Ok(())) = timeout(SENDING, pieces.send(event.into())).await {
            ends().await;
        }
    };
    if timeout(ANSWER, talk.give(text.as_bytes())).await.is_err() {
        return fails().await;
    }
    loop {
        let about = match timeout(NEXT, talk.answer()).await {
            Err(_) => return fails().await, // the models hang
            Ok(Err(_)) => return,
            Ok(Ok((about, _))) => about,
        };
        let Some(size) = about.get("event").and_then(Value::as_u64) else {
            return ends().await;
        };
        let passes = async {
            let mut left = size;
            while left > 0 {
                let (_, piece) = talk.answer().await.ok()?;
                left = left.checked_sub(piece.len() as u64)?;
                if piece.is_empty() {
                    return None;
                }
                pieces.send(piece).await.ok()?;
            }
            Some(())
        };
        let until = Instant::now() + SENDING + longer(size);
        if !matches!(timeout_at(until, passes).await, Ok(Some(()))) {
            return;
        }
    }
}

fn busy() -> Said {
    Said::error(
        StatusCode::SERVICE_UNAVAILABLE,
        gateway::TEXTS.at("busy").words(),
    )
}

#[cfg(test)]
mod tests {
    use super::*;

    /// What a page gets of a reply when the speech models `say` this and then nothing for long, and
    /// how long that took.
    async fn told(say: &[Value], leaves: bool, is_here: bool) -> (Vec<Bytes>, Duration) {
        let (mut talk, mut python) = Talk::pair().unwrap();
        let (pieces, mut taken) = mpsc::channel(1);
        let say = say.to_vec();
        let speaks = tokio::spawn(async move {
            while !python.answer().await.unwrap().0["end"].is_boolean() {}
            for said in say {
                let sound = said.get("event").map_or(&b""[..], |_| b"an event");
                python.say(said, &[]).await.unwrap();
                if !sound.is_empty() {
                    python.say(json!({}), sound).await.unwrap();
                }
                tokio::time::sleep(CHECK).await;
            }
            if !leaves {
                tokio::time::sleep(NEXT * 2).await;
            }
        });
        let page = tokio::spawn(async move {
            let mut all = Vec::new();
            while let Some(piece) = taken.recv().await {
                all.push(piece);
            }
            all
        });
        let began = Instant::now();
        events(&mut talk, "One thing.", &pieces, move || is_here).await;
        let took = began.elapsed();
        drop((pieces, talk));
        speaks.abort();
        (page.await.unwrap(), took)
    }

    #[tokio::test(start_paused = true)]
    async fn a_reply_whose_models_hang_ends_with_an_error_and_not_as_a_broken_one() {
        let (mut talk, _python) = Talk::pair().unwrap();
        let (pieces, mut taken) = mpsc::channel(4);
        let began = Instant::now();
        events(&mut talk, "One thing.", &pieces, || true).await;
        assert_eq!(began.elapsed(), NEXT);
        let error: Value = serde_json::from_slice(&taken.recv().await.unwrap()).unwrap();
        assert_eq!(error["type"], "error");
        assert_eq!(taken.recv().await.unwrap(), Bytes::new());
    }

    #[tokio::test(start_paused = true)]
    async fn who_signs_out_waits_for_no_model() {
        let (mut talk, _python) = Talk::pair().unwrap();
        let (pieces, mut taken) = mpsc::channel(4);
        let began = Instant::now();
        events(&mut talk, "One thing.", &pieces, || false).await;
        assert!(began.elapsed() < CHECK * 2, "{:?}", began.elapsed());
        drop(pieces);
        assert_eq!(taken.recv().await, None);
    }

    #[tokio::test(start_paused = true)]
    async fn a_page_that_does_not_take_the_end_of_a_reply_is_given_up() {
        for whole in [true, false] {
            let (mut talk, mut python) = Talk::pair().unwrap();
            let (pieces, _taken) = mpsc::channel(1);
            python.say(json!({"event": 8}), &[]).await.unwrap();
            python.say(json!({}), b"an event").await.unwrap();
            if whole {
                python.say(json!({"over": true}), &[]).await.unwrap();
            }
            let spoken = events(&mut talk, "One thing.", &pieces, || true);
            let longest = NEXT + SENDING * 2;
            assert!(timeout(longest + CHECK, spoken).await.is_ok(), "{whole}");
        }
    }

    #[tokio::test(start_paused = true)]
    async fn a_reply_is_whole_only_when_the_speech_models_say_so() {
        let event = json!({"event": 8});
        let (all, _) = told(std::slice::from_ref(&event), true, true).await;
        assert_eq!(all, ["an event"]);
        let (all, _) = told(&[json!({"end": true})], false, true).await;
        assert_eq!(all, [""]);
        // Who has signed out hears nothing more from the next look on.
        let (all, took) = told(&[event.clone(), event.clone(), event], false, false).await;
        assert_eq!(all, ["an event"]);
        assert!(took < CHECK * 2);
    }

    #[test]
    fn a_reply_is_named_by_its_request_or_by_its_number() {
        let key = "c".repeat(32);
        let named = |body: Value| {
            let Value::Object(mut body) = body else {
                unreachable!()
            };
            body.insert("chat".into(), key.as_str().into());
            match which(&body)?.1 {
                Which::OfRequest(request) => Some(request),
                Which::Turn(turn) => Some(turn.to_string()),
            }
        };
        assert_eq!(named(json!({"turn": 3})).unwrap(), "3");
        assert_eq!(named(json!({"turn": 3, "request": "a"})).unwrap(), "a");
        for none in [
            json!({}),
            json!({"turn": true}),
            json!({"turn": -1}),
            json!({"turn": 1.0}),
            json!({"turn": u64::MAX}),
            json!({"turn": 3, "request": null}),
        ] {
            assert_eq!(named(none.clone()), None, "{none}");
        }
    }
}
