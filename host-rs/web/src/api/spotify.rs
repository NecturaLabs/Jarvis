//! Spotify for an account: its sign-in, begun by the page or a computer, and what a computer asks.
//!
//! Each account has a login of its own in its folder, which neither the page nor a computer sees.

use std::{
    collections::HashMap,
    fs::DirBuilder,
    io,
    net::{IpAddr, SocketAddr},
    os::unix::fs::DirBuilderExt as _,
    path::{Path, PathBuf},
    sync::{Arc, Mutex, MutexGuard, PoisonError},
    time::{Duration, Instant},
};

use anyhow::ensure;
use form_urlencoded::Serializer;
use http::StatusCode;
use jarvis_program::{pyjson::quoted, request};
use jarvis_system::until::Until;
use jarvis_tools_spotify::{
    Caller, Memory, SIGN_IN, Session, Spotify, Step,
    api::is_true,
    facts::{FACTS, say},
    names::Item,
    offered, tokens,
    world::Computer,
};
use jarvis_tools_web::wire::{Later, Opened, Secure, System, Wire};
use rustls::RootCertStore;
use serde::Deserialize;
use serde_json::{Map, Value, json};
use tokio::{net::TcpStream, runtime::Handle, time::timeout};

use super::{
    AfterChange as _, Answer, Api, Asked, Halt, SESSION_COOKIE, Said, files,
    sign_in::{MOST_FIELDS, is_code, only, redirect},
};
use crate::{
    link::Question,
    store::{
        access::{FLOW_SECONDS, Identity},
        base64url, hashed, random, sha256, token,
    },
};

const COOKIE: &str = "jarvis-spotify";
const CALLBACK: &str = "/spotify/callback";
const COMPUTER_START: &str = "/spotify/cli";
/// What is kept of a sign-in that a computer began: before and after its browser came.
const TICKET: &str = "cli-spotify-ticket:";
const FLOW: &str = "cli-spotify-flow:";
/// The largest call of an operation.
pub const LARGEST_BODY: usize = 32_768;
/// What one account may have under way at once, of its calls and sign-ins and apart from them of its
/// disconnects. More would let it take every request's place.
const MOST_AT_ONCE: usize = 3;
/// How long a call may take, and until when it may send a command. A client that waits longer hears
/// that it may have run; a renewal of the login that began goes on to its end.
const LONGEST_CALL: Duration = Duration::from_secs(180);
const LONGEST_COMMAND: Duration = Duration::from_secs(90);
/// Names the Python server is asked to say at once, and characters of each: it reads no more.
const NAMES_AT_ONCE: usize = 50;
const LONGEST_NAME: usize = 200;

/// The app people sign in to, and how the operations behave.
#[derive(Deserialize)]
pub struct Told {
    client_id: String,
    setting: Map<String, Value>,
    /// Where a test has its own Spotify: on this PC, without TLS.
    stand_in: Option<SocketAddr>,
}

pub struct Music {
    spotify: Spotify,
    client_id: String,
    setting: Map<String, Value>,
    /// Until when Spotify takes no request of an account, and whether its quota is why.
    held: Mutex<HashMap<String, (Instant, bool)>>,
    /// How much each account has under way.
    under_way: Mutex<HashMap<(String, Kind), usize>>,
    /// How often each account was disconnected. A sign-in from before the last time saves nothing.
    ended: Mutex<HashMap<String, u64>>,
}

/// What takes a place of an account. A disconnect must not wait for a call to end.
#[derive(Clone, Copy, PartialEq, Eq, Hash)]
enum Kind {
    Call,
    Disconnect,
}

/// One of an account's places, free again when this is dropped.
struct Place<'a> {
    music: &'a Music,
    of: (String, Kind),
}

impl Drop for Place<'_> {
    fn drop(&mut self) {
        let mut under_way = lock(&self.music.under_way);
        if let Some(count) = under_way.get_mut(&self.of) {
            *count -= 1;
            if *count == 0 {
                under_way.remove(&self.of);
            }
        }
    }
}

fn lock<T>(held: &Mutex<T>) -> MutexGuard<'_, T> {
    held.lock().unwrap_or_else(PoisonError::into_inner)
}

struct StandIn(SocketAddr);

impl Wire for StandIn {
    fn resolve<'a>(&'a self, _: &'a str, _: u16) -> Later<'a, io::Result<Vec<IpAddr>>> {
        Box::pin(async { Ok(vec![self.0.ip()]) })
    }

    fn open<'a>(&'a self, _: SocketAddr, _: Option<Secure<'a>>) -> Later<'a, io::Result<Opened>> {
        Box::pin(async {
            let stream = Box::new(TcpStream::connect(self.0).await?);
            Ok(Opened {
                stream,
                http2: false,
            })
        })
    }
}

/// An account while an operation is done for it.
struct Account<'a> {
    api: &'a Api,
    music: &'a Music,
    profile: &'a str,
    /// How often it had been disconnected when this began.
    ended: u64,
}

impl Caller for Account<'_> {
    fn sounds(&self, names: Vec<String>) -> Later<'_, Vec<Option<String>>> {
        Box::pin(async move {
            let mut all = Vec::with_capacity(names.len());
            for some in names.chunks(NAMES_AT_ONCE) {
                let cut = |name: &String| name.chars().take(LONGEST_NAME).collect();
                let names: Vec<String> = some.iter().map(cut).collect();
                let said = self.api.link.ask(Question::Sounds { names: &names }).await;
                let said = said.and_then(|said| serde_json::from_slice(&said).ok());
                let mut said: Vec<Option<String>> = said.unwrap_or_default();
                said.resize(some.len(), None);
                all.append(&mut said);
            }
            all
        })
    }

    fn keep(&self, memory: &Memory) -> Later<'_, ()> {
        self.music.hold(self.profile, memory);
        Box::pin(async {})
    }

    fn may_save(&self) -> Later<'_, bool> {
        Box::pin(async {
            self.music.ended(self.profile) == self.ended && self.api.may_link(self.profile)
        })
    }
}

impl Music {
    /// Spotify must show a certificate of one of `roots`.
    pub fn new(told: Told, roots: RootCertStore) -> anyhow::Result<Self> {
        let wire: Arc<dyn Wire> = match told.stand_in {
            None => Arc::new(System::new(roots)?),
            Some(at) => {
                ensure!(at.ip().is_loopback(), "a stand-in is on this PC");
                Arc::new(StandIn(at))
            }
        };
        Ok(Self {
            spotify: Spotify::new(wire, Arc::new(Computer::default())),
            client_id: told.client_id,
            setting: told.setting,
            held: Mutex::default(),
            under_way: Mutex::default(),
            ended: Mutex::default(),
        })
    }

    /// Waits until each login that is being renewed is saved: Spotify takes the old one no more.
    pub async fn finish(&self) {
        self.spotify.finish().await;
    }

    /// A place for one more of an account's `kind`, if it has one left.
    fn place(&self, profile: &str, kind: Kind) -> Option<Place<'_>> {
        let of = (profile.to_owned(), kind);
        let mut under_way = lock(&self.under_way);
        let count = under_way.entry(of.clone()).or_default();
        (*count < MOST_AT_ONCE).then(|| {
            *count += 1;
            Place { music: self, of }
        })
    }

    fn ended(&self, profile: &str) -> u64 {
        lock(&self.ended).get(profile).copied().unwrap_or_default()
    }

    /// Lets no request of an account out for as long as Spotify asked, or longer if that holds.
    fn hold(&self, profile: &str, memory: &Memory) {
        let Some((seconds, quota)) = memory.blocked else {
            return;
        };
        let now = Instant::now();
        let until = now + Duration::try_from_secs_f64(seconds).unwrap_or_default();
        let mut held = lock(&self.held);
        held.retain(|_, (until, _)| *until > now);
        let known = held.entry(profile.to_owned()).or_insert((until, quota));
        if known.0 < until {
            *known = (until, quota);
        }
    }

    fn held(&self, profile: &str) -> Option<(f64, bool)> {
        let (until, quota) = *lock(&self.held).get(profile)?;
        let left = until.saturating_duration_since(Instant::now());
        (!left.is_zero()).then_some((left.as_secs_f64(), quota))
    }

    /// Does one step of an operation with the login in `file`, and sends no command after `until`.
    /// `session` is of one request.
    async fn step(
        &self,
        account: &Account<'_>,
        session: &Session,
        (file, until): (&Path, Until),
        (name, step, args): (&str, Step, &Item),
    ) -> anyhow::Result<Value> {
        let mut given = self.setting.clone();
        given.insert("client_id".into(), self.client_id.clone().into());
        given.insert("file".into(), json!(file));
        let blocked = self.held(account.profile);
        given.insert("before".into(), json!({"blocked": blocked, "queued": []}));
        given.insert("until".into(), json!(until));
        let given = given.into();
        let said = self
            .spotify
            .call(session, name, step, args, &given, account);
        let said = said
            .await
            .map_err(|_| anyhow::anyhow!("no such operation"))?;
        self.hold(account.profile, &Memory::deserialize(&said["kept"])?);
        Ok(said)
    }
}

/// The file with an account's login, in no linked folder. Both servers and what uses the login
/// follow no link at the file.
fn login_file(profile: &Path) -> io::Result<PathBuf> {
    let mut folder = profile.to_owned();
    for part in ["state", "jarvis", ""] {
        match DirBuilder::new().mode(0o700).create(&folder) {
            Err(error) if error.kind() != io::ErrorKind::AlreadyExists => return Err(error),
            _ => {}
        }
        if !folder.symlink_metadata()?.is_dir() {
            return Err(io::ErrorKind::NotADirectory.into());
        }
        folder.push(part);
    }
    Ok(folder.join("spotify-token.json"))
}

fn words(name: &str) -> String {
    say("account", name, &[])
}

fn error(status: StatusCode, name: &str) -> Said {
    Said::error(status, &words(name))
}

/// A page of its own in the browser that a computer sent to Spotify.
fn page(status: StatusCode, name: &str, cookie: (&'static str, String)) -> Said {
    let html = format!(
        "<!doctype html><meta charset=utf-8><title>Jarvis Spotify</title><p>{}</p>",
        words(name)
    );
    Said {
        kind: "text/html; charset=utf-8".to_owned(),
        body: html.into(),
        ..Said::empty(status, vec![cookie])
    }
}

/// What the computer is told that did not get as far as Spotify, or no answer from it.
fn unanswered(text: &str) -> Value {
    json!({"ok": false, "text": text, "origin": "tool_status"})
}

/// What the computer is told of `work`, also when it takes too long.
async fn in_time(
    work: impl Future<Output = anyhow::Result<Value>>,
    reads: bool,
) -> anyhow::Result<Value> {
    match timeout(LONGEST_CALL, work).await {
        Ok(said) => Ok(answer(&said?)),
        Err(_) => {
            let name = if reads { "slow" } else { "uncertain" };
            Ok(unanswered(&say("request", name, &[])))
        }
    }
}

/// How the computer is told what became of an operation.
fn answer(said: &Value) -> Value {
    let (told, ok) = match &said["answer"] {
        Value::Null => (&said["failed"], false),
        told => (told, told["ok"] == true),
    };
    let origin = if told["outside"] == true {
        "spotify"
    } else {
        "tool_status"
    };
    json!({"ok": ok, "text": told["text"], "origin": origin})
}

impl Api {
    /// What does the operations, when accounts can link Spotify and it is not Python that does them.
    fn music(&self) -> Result<Option<&Music>, Halt> {
        if self.music_in_python {
            Err(Halt::HandOn)
        } else {
            Ok(self.music.as_ref())
        }
    }

    fn spotify_file(&self, profile: &str) -> io::Result<PathBuf> {
        login_file(&self.chats.profiles.join(profile))
    }

    /// Whether an account has a login of its own. A link is none.
    fn has_spotify(&self, profile: &str) -> bool {
        self.spotify_file(profile)
            .is_ok_and(|file| tokens::has_login(&file))
    }

    pub(super) fn spotify_status(&self, asked: &Asked<'_>, profile: &str) -> Answer {
        let configured = self.music()?.is_some();
        let linked = configured && self.has_spotify(profile);
        let said = json!({"configured": configured, "linked": linked});
        Ok(files::shown(asked, Said::json(StatusCode::OK, &said)))
    }

    /// The address a computer opens for its user to sign in at Spotify, which works once.
    pub(super) fn spotify_connect(&self, asked: &Asked<'_>, profile: &str) -> Answer {
        let said = if self.music()?.is_some() {
            let ticket = token()?;
            self.access.begin(&format!("{TICKET}{ticket}"), profile)?;
            let url = format!("{}{COMPUTER_START}?ticket={ticket}", asked.call.origin);
            Said::json(
                StatusCode::OK,
                &json!({"url": url, "expires_in": FLOW_SECONDS}),
            )
        } else {
            error(StatusCode::SERVICE_UNAVAILABLE, "unconfigured")
        };
        Ok(files::shown(asked, said))
    }

    pub(super) fn spotify_disconnect(&self, asked: &Asked<'_>, profile: &str) -> Answer {
        let said = match self.music()? {
            None => error(StatusCode::SERVICE_UNAVAILABLE, "unconfigured"),
            Some(music) if self.forget_spotify(music, profile) => Said::json(
                StatusCode::OK,
                &json!({"disconnected": true, "linked": false}),
            ),
            Some(_) => error(StatusCode::INTERNAL_SERVER_ERROR, "not_disconnected"),
        };
        Ok(files::shown(asked, said))
    }

    /// Deletes the login of an account, once whoever renews or saves it has ended. A sign-in that is
    /// under way saves nothing any more.
    fn forget_spotify(&self, music: &Music, profile: &str) -> bool {
        *lock(&music.ended).entry(profile.to_owned()).or_default() += 1;
        let Some(_place) = music.place(profile, Kind::Disconnect) else {
            return false;
        };
        let Ok(file) = self.spotify_file(profile) else {
            return false;
        };
        let forgets = async { timeout(LONGEST_CALL, tokens::forget(&file)).await };
        matches!(Handle::current().block_on(forgets), Ok(Ok(())))
    }

    /// Does an operation for a computer.
    pub(super) fn spotify_action(&self, asked: &Asked<'_>, profile: &str) -> Answer {
        let Some(music) = self.music()? else {
            let said = error(StatusCode::SERVICE_UNAVAILABLE, "unconfigured");
            return Ok(files::shown(asked, said));
        };
        if asked
            .body
            .get("callers")
            .is_some_and(|callers| callers != false)
        {
            return Err(Halt::HandOn); // the Python server knows what people in a call may do
        }
        let refused = |words: &str| {
            let said = Said::error(StatusCode::BAD_REQUEST, words);
            Ok(files::shown(asked, said))
        };
        let Some(name) = asked.words("op") else {
            return refused("Invalid request.");
        };
        let file = self.spotify_file(profile);
        let Some(file) = file.ok().filter(|file| tokens::has_login(file)) else {
            let said = error(StatusCode::PRECONDITION_REQUIRED, "unlinked");
            return Ok(files::shown(asked, said));
        };
        let Some(operation) = offered::operation(name) else {
            return refused(&say("account", "unknown", &[("name", &quoted(name))]));
        };
        let args = asked.body.get("args").filter(|args| is_true(Some(args)));
        let mut args = match operation.check(args.unwrap_or(&json!({}))) {
            Ok(args) => args,
            Err(words) => return refused(&words),
        };
        let Some(_place) = music.place(profile, Kind::Call) else {
            let said = Said::json(StatusCode::OK, &unanswered(&words("busy")));
            return Ok(files::shown(asked, said));
        };
        let account = Account {
            api: self,
            music,
            profile,
            ended: music.ended(profile),
        };
        let (session, until) = (Session::default(), Until::after(LONGEST_COMMAND));
        let login = (file.as_path(), until);
        let work = async {
            if operation.prepares {
                let step = (name, Step::Prepare, &args);
                let mut said = music.step(&account, &session, login, step).await?;
                match said["args"].take() {
                    Value::Object(found) => args = found,
                    _ => return Ok(said),
                }
            }
            let step = (name, Step::Run, &args);
            music.step(&account, &session, login, step).await
        };
        let work = request::within(asked.request, in_time(work, operation.reads));
        // It may have done something, so nobody else may take it up.
        let said = Handle::current().block_on(work).after_change()?;
        Ok(files::shown(asked, Said::json(StatusCode::OK, &said)))
    }

    /// The page at Spotify that asks for consent, and the cookie that binds the way back to it.
    /// `kept` makes what is remembered of the flow from its verifier.
    fn consent_page(
        &self,
        asked: &Asked<'_>,
        music: &Music,
        name: &str,
        kept: impl FnOnce(&str, &str) -> String,
    ) -> Answer {
        let (state, verifier) = (token()?, base64url(&random::<64>()?));
        self.access
            .begin(&format!("{name}{state}"), &kept(&state, &verifier))?;
        let mut query = Serializer::new(String::new());
        query
            .append_pair("client_id", &music.client_id)
            .append_pair("response_type", "code")
            .append_pair("redirect_uri", &format!("{}{CALLBACK}", asked.call.origin))
            .append_pair("code_challenge_method", "S256")
            .append_pair("code_challenge", &base64url(&sha256(verifier.as_bytes())))
            .append_pair("state", &state)
            .append_pair("scope", &FACTS.scopes.join(" "));
        let to = format!("{}?{}", FACTS.authorize, query.finish());
        let cookie = asked.set_cookie(COOKIE, &state, FLOW_SECONDS);
        Ok(redirect(to, vec![cookie]))
    }

    /// Where a computer sends the browser of its user.
    pub(super) fn spotify_for_computer(&self, asked: &Asked<'_>) -> Answer {
        let Some(music) = self.music()? else {
            return Ok(error(StatusCode::UNAUTHORIZED, "sign_in"));
        };
        let ticket = only(&asked.call.query, "ticket", 4).filter(|ticket| super::is_token(ticket));
        let profile = match ticket {
            Some(ticket) => self.access.take(&format!("{TICKET}{ticket}"))?,
            None => None,
        };
        let Some(profile) = profile.filter(|profile| !profile.is_empty()) else {
            return Ok(error(StatusCode::BAD_REQUEST, "expired"));
        };
        if self.is_someone_else(asked, &profile)? {
            return Ok(error(StatusCode::CONFLICT, "someone_else"));
        }
        self.consent_page(asked, music, FLOW, |state, verifier| {
            format!("{profile}:{}:{verifier}", hashed(state))
        })
    }

    /// Whether the browser of a computer's sign-in is signed in to another account: its user would
    /// give their own Spotify to that computer's.
    fn is_someone_else(&self, asked: &Asked<'_>, profile: &str) -> anyhow::Result<bool> {
        let user = self.identity(asked)?;
        Ok(user.is_some_and(|user| user.profile != profile))
    }

    /// Whether an account may get a login: it may use Jarvis, and is not paused.
    fn may_link(&self, profile: &str) -> bool {
        let is_paused = || self.usage.paused(profile);
        self.may_enter(profile).is_ok_and(|may| may) && is_paused().is_ok_and(|paused| !paused)
    }

    /// Who is signed in and accepted the terms, or the answer for anyone else.
    fn listener(&self, asked: &Asked<'_>) -> anyhow::Result<Result<Identity, Said>> {
        let Some(user) = self.identity(asked)? else {
            return Ok(Err(error(StatusCode::UNAUTHORIZED, "sign_in")));
        };
        Ok(if self.consent.accepted(&user.profile)? {
            Ok(user)
        } else if asked.wanted.path == CALLBACK {
            let expired = asked.set_cookie(COOKIE, "", 0);
            Err(redirect(format!("{}/", self.page), vec![expired]))
        } else {
            let terms = json!({"error": super::TERMS_FIRST, "terms": true});
            Err(Said::json(StatusCode::FORBIDDEN, &terms))
        })
    }

    /// Where the page sends its user.
    pub(super) fn spotify_start(&self, asked: &Asked<'_>) -> Answer {
        let Some(music) = self.music()? else {
            return Ok(error(StatusCode::UNAUTHORIZED, "sign_in"));
        };
        let user = match self.listener(asked)? {
            Ok(user) => user,
            Err(said) => return Ok(said),
        };
        let bound = self.bound_to(asked, &user);
        self.consent_page(asked, music, "", |_, verifier| {
            format!("{bound}:{verifier}")
        })
    }

    /// What binds a flow that the page began to its session and account.
    fn bound_to(&self, asked: &Asked<'_>, user: &Identity) -> String {
        let folder = self.chats.profiles.join(&user.profile);
        let session = asked.cookie(SESSION_COOKIE);
        hashed(&format!("{session}:{}", folder.display()))
    }

    /// The way back from Spotify.
    pub(super) fn spotify_back(&self, asked: &Asked<'_>) -> Answer {
        let Some(music) = self.music()? else {
            return Ok(error(StatusCode::UNAUTHORIZED, "sign_in"));
        };
        let expired = asked.set_cookie(COOKIE, "", 0);
        let query = &asked.call.query;
        let named = |name| only(query, name, MOST_FIELDS);
        // `cookie` gives nothing but a token, so the state is one too.
        let back = named("code")
            .zip(named("state"))
            .filter(|(code, state)| is_code(code) && state == asked.cookie(COOKIE));
        if let Some((code, state)) = &back
            && let Some(kept) = self.access.take(&format!("{FLOW}{state}"))?
        {
            let mut parts = kept.splitn(3, ':');
            let (profile, _, verifier) = (parts.next(), parts.next(), parts.next());
            let done = match profile.zip(verifier) {
                Some((profile, _)) if self.is_someone_else(asked, profile)? => {
                    return Ok(page(StatusCode::CONFLICT, "someone_else", expired));
                }
                Some((profile, verifier)) => self.save(asked, music, profile, code, verifier),
                None => false,
            };
            return Ok(if done {
                page(StatusCode::OK, "connected", expired)
            } else {
                page(StatusCode::BAD_REQUEST, "failed", expired)
            });
        }
        let user = match self.listener(asked)? {
            Ok(user) => user,
            Err(said) => return Ok(said),
        };
        let kept = match &back {
            Some((_, state)) => self.access.take(state)?,
            None => None,
        };
        let bound = self.bound_to(asked, &user);
        let done = back.zip(kept).is_some_and(|((code, _), kept)| {
            let verifier = kept.split_once(':').filter(|(of, _)| *of == bound);
            verifier.is_some_and(|(_, verifier)| {
                self.save(asked, music, &user.profile, &code, verifier)
            })
        });
        let result = if done { "connected" } else { "failed" };
        let to = format!("{}/?spotify={result}", self.page);
        Ok(redirect(to, vec![expired]))
    }

    /// Trades the code for a login of the account, over any older one. Whether that worked.
    fn save(
        &self,
        asked: &Asked<'_>,
        music: &Music,
        profile: &str,
        code: &str,
        verifier: &str,
    ) -> bool {
        let ended = music.ended(profile);
        let Some(_place) = music.place(profile, Kind::Call) else {
            return false;
        };
        // It may have been revoked or paused since the flow began.
        if !self.may_link(profile) {
            return false;
        }
        let Ok(file) = self.spotify_file(profile) else {
            return false;
        };
        let callback = format!("{}{CALLBACK}", asked.call.origin);
        let args = json!({"callback": callback, "code": code, "verifier": verifier});
        let args = args.as_object().cloned().unwrap_or_default();
        let account = Account {
            api: self,
            music,
            profile,
            ended,
        };
        let session = Session::default();
        let login = (file.as_path(), Until::after(LONGEST_COMMAND));
        let work = music.step(&account, &session, login, (SIGN_IN, Step::Run, &args));
        let work = timeout(LONGEST_CALL, work);
        let said = Handle::current().block_on(request::within(asked.request, work));
        matches!(said, Ok(Ok(said)) if said.get("failed").is_none())
    }

    /// Ends the login of whoever uses the page, and what they have running with it.
    pub(super) fn spotify_leave(&self, _: &Asked<'_>, user: &Identity) -> Answer {
        let Some(music) = self.music()? else {
            return Err(Halt::HandOn);
        };
        let profile = &user.profile;
        self.ask(Question::StopProfile { profile }).after_change()?;
        Ok(if self.forget_spotify(music, profile) {
            Said::json(StatusCode::OK, &json!({}))
        } else {
            error(StatusCode::INTERNAL_SERVER_ERROR, "not_disconnected")
        })
    }
}

#[cfg(test)]
mod tests {
    #![expect(clippy::unwrap_used, reason = "a test stops at what is wrong")]

    use std::future::pending;

    use super::*;

    #[tokio::test(start_paused = true)]
    async fn a_call_ends_also_when_spotify_never_does() {
        for (reads, words) in [(true, "in time"), (false, "may not have run")] {
            let begun = tokio::time::Instant::now();
            let said = in_time(pending(), reads).await.unwrap();
            assert_eq!(begun.elapsed(), LONGEST_CALL);
            assert_eq!(said["ok"], false);
            assert!(said["text"].as_str().unwrap().contains(words), "{said}");
        }
    }
}
