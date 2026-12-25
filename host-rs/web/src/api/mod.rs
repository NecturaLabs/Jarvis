//! What this program answers about accounts: who is signed in, and what they may see and change.
//!
//! A request is checked in the order the Python server checks it. One that cannot be answered ends its
//! connection without an answer (`Halt`).

mod artifacts;
mod chats;
mod diagnostics;
mod document;
mod files;
pub mod gateway;
mod image;
mod known;
mod memories;
mod oauth;
mod own;
mod owner;
mod places;
mod profile;
mod releases;
pub mod room;
mod send;
mod shared;
mod sign_in;
pub mod sites;
pub mod spotify;
#[cfg(test)]
mod tests;
mod turn_sites;
mod upload;
mod voice;
mod waiting;

use std::{
    cell::OnceCell,
    path::PathBuf,
    sync::{Arc, Mutex, Weak, atomic::AtomicBool},
    time::Duration,
};

use bytes::Bytes;
use http::StatusCode;
use jarvis_accounts::site::is_closed;
use jarvis_model::server::Model;
use jarvis_program::pyjson;
use jarvis_tools_web::wire::{System, authorities};
use serde_json::{Map, Value, json};
use tokio::{
    runtime::Handle,
    sync::{Semaphore, mpsc},
    task::{JoinError, spawn_blocking},
    time::Instant,
};

use crate::{
    door::{Call, Wanted},
    engine::meter::Books,
    link::{Accounts, Link, Provider, Question},
    runs::{Life, Stores, engine::Engines},
    shown::Shown,
    speech::Speech,
    store::{
        About, Db, Refused,
        access::{Access, Identity},
        artifacts::Artifacts,
        chats::Files,
        consent::Consent,
        devices::Devices,
        hashed,
        settings::{self, Choices},
        usage::{ON_THE_PAGE, Usage},
    },
    told::SignIn,
    workspace::{LARGEST_PREVIEW, download::Walks},
};
pub use chats::is_id;
pub use diagnostics::Told as Checked;
pub use gateway::voice::finds_speech;
use known::Known;
use oauth::{Exchange, Google};
pub use profile::{Told as Settled, settings_in};
use room::{Patience, Place, Rooms};
use voice::is_recording;
pub use voice::is_socket;

/// What every request may send.
pub const LARGEST_BODY: usize = jarvis_contracts::LIMITS.at("json_body").at("bytes").whole();
/// What a computer that signs in may send.
const LARGEST_DEVICE_BODY: usize = jarvis_contracts::LIMITS
    .at("json_body")
    .at("device_bytes")
    .whole();
/// Edited text and what is around it, each letter of it escaped.
const LARGEST_EDIT: usize = LARGEST_PREVIEW * 2 + 4096;
/// A document as Base64, and what is around it.
const LARGEST_FILE: usize = 4 * jarvis_contracts::LIMITS
    .at("document")
    .at("bytes")
    .whole()
    .div_ceil(3)
    + 4096;
const SESSION_COOKIE: &str = "jarvis-chat";
/// The header of what a page may load. An answer without its own gets the site's.
pub const POLICY: &str = "Content-Security-Policy";
const SIGN_IN_FIRST: &str = "Sign in to Jarvis first.";
const TERMS_FIRST: &str = jarvis_contracts::TEXTS
    .at("service")
    .at("terms_first")
    .words();
const MAINTENANCE: &str = jarvis_contracts::TEXTS
    .at("service")
    .at("maintenance")
    .words();

/// What an answer holds.
#[derive(Debug)]
pub enum Content {
    Whole(Bytes),
    /// It is made while it is sent.
    Pieces(Box<Pieces>),
}

#[derive(Debug)]
pub struct Pieces {
    pub size: Option<u64>,
    /// An empty one says that nothing is missing: without it the reply ends as a broken one.
    pub taken: mpsc::Receiver<Bytes>,
    /// When it ends as a broken one, however much is missing.
    pub until: Option<Instant>,
}

impl<T: Into<Bytes>> From<T> for Content {
    fn from(whole: T) -> Self {
        Self::Whole(whole.into())
    }
}

/// An answer, without the headers every answer has.
#[derive(Debug)]
pub struct Said {
    pub status: StatusCode,
    pub kind: String,
    pub body: Content,
    /// `Location` and cookies, in the order they are sent.
    pub extra: Vec<(&'static str, String)>,
    /// The sign-in that ended with it.
    pub sign_in: Option<SignIn>,
}

impl Said {
    fn json(status: StatusCode, body: &Value) -> Self {
        Self {
            status,
            kind: "application/json".to_owned(),
            body: pyjson::dumps(body).into(),
            extra: Vec::new(),
            sign_in: None,
        }
    }

    pub fn error(status: StatusCode, words: &str) -> Self {
        Self::json(status, &json!({"error": words}))
    }

    /// The words of an [`Said::error`], or "".
    pub(super) fn words(&self) -> String {
        let Content::Whole(body) = &self.body else {
            return String::new();
        };
        let body: Value = serde_json::from_slice(body).unwrap_or_default();
        body["error"].as_str().unwrap_or_default().to_owned()
    }

    fn empty(status: StatusCode, extra: Vec<(&'static str, String)>) -> Self {
        Self {
            status,
            kind: "text/plain".to_owned(),
            body: Bytes::new().into(),
            extra,
            sign_in: None,
        }
    }
}

/// Makes a file of any kind, for which it is looked at who asks before its body.
const CREATE: &str = "/api/files/create";
/// What is said of an address that is not there.
pub const NOWHERE: &str = "Page not found.";

/// Why there is no answer: it failed. The connection ends then, as nobody can say how far it came.
#[derive(Debug)]
pub struct Halt(pub anyhow::Error);

impl From<anyhow::Error> for Halt {
    fn from(error: anyhow::Error) -> Self {
        Self(error)
    }
}

impl From<JoinError> for Halt {
    fn from(_: JoinError) -> Self {
        // What a panic says may hold part of a request: its place is in the log already.
        Self(anyhow::anyhow!("it panicked"))
    }
}

impl Halt {
    /// A request came here that is another part's to answer.
    fn misplaced() -> Self {
        Self(anyhow::anyhow!("another part of the server answers this"))
    }
}

type Answer = Result<Said, Halt>;

/// Why the body of a request is not read.
#[derive(Debug)]
pub enum Turned {
    Halt(Halt),
    /// There is no room for it. Whose it is, for the log, here and below.
    NoRoom(String),
    Said(Box<Said>, String),
}

impl From<anyhow::Error> for Turned {
    fn from(error: anyhow::Error) -> Self {
        Self::Halt(error.into())
    }
}

impl From<Halt> for Turned {
    fn from(halt: Halt) -> Self {
        Self::Halt(halt)
    }
}

/// A request with its whole body read.
struct Asked<'a> {
    wanted: &'a Wanted,
    call: &'a Call,
    body: Map<String, Value>,
    /// Its ID in the log.
    request: &'a str,
    /// Whose request it is, once that is known.
    account: &'a OnceCell<String>,
}

/// One opaque token of a browser's cookies, or "". A name said twice counts for nothing.
fn cookie<'a>(cookies: &'a str, name: &str, secure: bool) -> &'a str {
    let prefix = if secure { "__Host-" } else { "" };
    let mut found = cookies.split(';').filter_map(|part| {
        let (key, value) = part.split_once('=')?;
        (key.trim().strip_prefix(prefix) == Some(name)).then(|| value.trim())
    });
    let (Some(value), None) = (found.next(), found.next()) else {
        return "";
    };
    let quoted = value.strip_prefix('"').and_then(|v| v.strip_suffix('"'));
    Some(quoted.unwrap_or(value))
        .filter(|value| is_token(value))
        .unwrap_or_default()
}

impl Asked<'_> {
    /// Whether a computer asks with its access token, and not the page.
    fn is_from_computer(&self) -> bool {
        gateway::is_of_it(&self.wanted.path)
    }

    /// Where the use of an account is counted.
    fn channel(&self) -> &'static str {
        if self.is_from_computer() {
            "cli"
        } else {
            "web"
        }
    }

    fn words(&self, name: &str) -> Option<&str> {
        self.body.get(name).and_then(Value::as_str)
    }

    /// One opaque token of the browser's cookies, or "".
    fn cookie(&self, name: &str) -> &str {
        let cookies = self.call.cookies.as_deref().unwrap_or_default();
        cookie(cookies, name, self.wanted.secure)
    }

    /// A cookie to set; an age of 0 deletes it.
    fn set_cookie(&self, name: &str, value: &str, age: i64) -> (&'static str, String) {
        let (prefix, flag) = if self.wanted.secure {
            ("__Host-", "; Secure")
        } else {
            ("", "")
        };
        let kept = format!("Path=/; Max-Age={age}; HttpOnly; SameSite=Lax{flag}");
        ("Set-Cookie", format!("{prefix}{name}={value}; {kept}"))
    }

    /// What is kept of the session's cookie, or "" without one.
    fn session(&self) -> String {
        match self.cookie(SESSION_COOKIE) {
            "" => String::new(),
            token => hashed(token),
        }
    }
}

fn is_token(words: &str) -> bool {
    words.len() == 43
        && words
            .bytes()
            .all(|byte| byte.is_ascii_alphanumeric() || matches!(byte, b'-' | b'_'))
}

/// Who may ask, and what answers.
#[derive(Clone, Copy)]
enum Route {
    Anyone(fn(&Api, &Asked<'_>) -> Answer),
    /// Someone signed in who accepted the terms.
    Member(fn(&Api, &Asked<'_>, &Identity) -> Answer),
    /// A signed-in computer whose account may use Jarvis now.
    Computer(fn(&Api, &Asked<'_>, &str) -> Answer),
}

fn route(is_post: bool, path: &str) -> Option<Route> {
    use Route::{Anyone, Member};
    Some(match (is_post, path) {
        (false, "/auth/start") => Anyone(|api, asked| api.start(asked, api.discord.as_ref())),
        (false, "/auth/callback") => Anyone(|api, asked| api.finish(asked, api.discord.as_ref())),
        (false, "/auth/google/start") => Anyone(|api, asked| api.start(asked, api.google.as_ref())),
        (false, "/auth/google/callback") => {
            Anyone(|api, asked| api.finish(asked, api.google.as_ref()))
        }
        (false, "/spotify/start") => Anyone(Api::spotify_start),
        (false, "/spotify/cli") => Anyone(Api::spotify_for_computer),
        (false, "/spotify/callback") => Anyone(Api::spotify_back),
        (true, "/spotify/disconnect") => Member(Api::spotify_leave),
        (true, "/auth/logout") => Anyone(Api::sign_out),
        (true, "/auth/link") => Member(Api::link),
        (true, "/device/start") => Anyone(Api::device_start),
        (true, "/device/token") => Anyone(Api::device_token),
        (true, "/device/logout") => Anyone(Api::device_sign_out),
        (false, "/api/me") => Anyone(Api::me),
        (false, "/api/wake") => Member(Api::wake),
        (false, "/api/vad/model") => Member(Api::vad),
        (false, path) if is_socket(path) => Anyone(Api::no_socket),
        // `Api::answer` has them answered elsewhere.
        (false, "/api/voice-preview") | (true, "/api/speak" | "/api/transcribe") => {
            Member(|_, _, _| Err(Halt::misplaced()))
        }
        (false, "/api/diagnostics") => Member(Api::diagnostics),
        (false, "/api/profile") => Member(Api::profile),
        (true, "/api/profile") => Member(Api::change_profile),
        (false, "/api/memories") => Member(Api::memories),
        (true, "/api/memories/forget") => Member(Api::forget_memories),
        (true, "/api/notes/forget") => Member(Api::forget_notes),
        (true, "/api/consent") => Anyone(Api::consent),
        (true, "/api/preferences") => Member(Api::preferences),
        (false, "/api/usage") => Member(Api::usage),
        (false, "/api/chats") => Member(|api, _, user| api.chats(user)),
        (false, "/api/chat") => Member(Api::chat),
        (false, "/api/tasks") => Member(Api::tasks),
        (false, "/api/files") => Member(|api, asked, user| api.files(asked, &user.profile, true)),
        (false, "/api/file") => Member(|api, asked, user| api.files(asked, &user.profile, false)),
        (false, "/api/download") => Member(|api, asked, user| api.download(asked, &user.profile)),
        (true, "/api/files/create") => {
            Member(|api, asked, user| api.create_file(asked, &user.profile))
        }
        (true, "/api/attachment/remove") => Member(Api::drop_file),
        (true, "/api/files/save") => Member(|api, asked, user| api.save_file(asked, &user.profile)),
        (true, "/api/files/rename") => {
            Member(|api, asked, user| api.rename_file(asked, &user.profile))
        }
        (true, "/api/files/delete") => {
            Member(|api, asked, user| api.delete_file(asked, &user.profile))
        }
        (false, "/api/artifacts") => Member(Api::artifacts),
        (false, "/api/artifact") => Member(Api::artifact),
        (false, "/api/artifact/preview") => Member(Api::preview),
        (true, "/api/artifacts/create") => Member(Api::create_artifact),
        (true, "/api/artifacts/save") => Member(Api::save_artifact),
        (true, "/api/artifacts/delete") => Member(Api::delete_artifact),
        (true, "/api/artifacts/share") => Member(Api::share_artifact),
        (false, "/api/shared/artifact") => Anyone(Api::shared_artifact),
        (false, "/artifact-auth/google/start") => {
            Anyone(|api, asked| api.view_start(asked, api.google.as_ref()))
        }
        (false, "/artifact-auth/discord/start") => {
            Anyone(|api, asked| api.view_start(asked, api.discord.as_ref()))
        }
        (true, shared::SIGN_OUT) => Anyone(Api::view_end),
        (false, path) if shared::is_page(path) => Anyone(Api::shared_page),
        (false, path) if document::is_document(path) => Anyone(Api::shared_document),
        (false, "/api/reply-image") => Member(Api::reply_image),
        (true, "/api/chats/rename") => Member(Api::rename_chat),
        (true, "/api/chats/compact") => Member(Api::compact_chat),
        (true, "/api/send") => Member(Api::send),
        (true, "/api/run/follow") => Member(Api::follow_run),
        (true, "/api/stop") => Member(Api::stop_run),
        (true, "/api/tasks/stop") => Member(Api::stop_task),
        (true, "/api/steer") => Member(Api::steer),
        (true, "/api/queue/add") => Member(Api::queue_add),
        (true, "/api/queue/edit") => Member(Api::queue_edit),
        (true, "/api/queue/remove") => Member(Api::queue_remove),
        (true, "/api/queue/send") => Member(Api::queue_send),
        (true, "/api/chats/effort") => Member(Api::chat_effort),
        (true, "/api/chats/delete") => Member(Api::delete_chat),
        (true, "/api/chats/delete-many") => Member(Api::delete_chats),
        (false, "/api/devices") => Member(|api, asked, user| {
            let devices = api.devices_of(asked, user)?;
            Ok(Said::json(StatusCode::OK, &devices))
        }),
        (true, "/api/devices/code") => Member(Api::device_code),
        (true, "/api/devices/allow") => Member(|api, asked, user| api.decide(asked, user, true)),
        (true, "/api/devices/deny") => Member(|api, asked, user| api.decide(asked, user, false)),
        (true, "/api/devices/revoke") => Member(Api::revoke_device),
        (false, "/api/sites") => Member(|api, asked, user| api.sites(asked, &user.profile)),
        (true, "/api/sites/create") => {
            Member(|api, asked, user| api.create_site(asked, &user.profile))
        }
        (true, "/api/sites/update") => {
            Member(|api, asked, user| api.change_site(asked, &user.profile))
        }
        (true, "/api/sites/delete") => {
            Member(|api, asked, user| api.delete_site(asked, &user.profile))
        }
        (false, path) if path.starts_with(sites::PREFIX) => Anyone(Api::hosted),
        (false, "/api/access") => Member(Api::access),
        (true, "/api/access/allow") => Member(Api::allow),
        (true, "/api/access/revoke") => Member(Api::revoke),
        (false, "/api/accounts") => Member(|api, _, user| api.accounts(user)),
        (
            true,
            "/api/accounts/tier"
            | "/api/accounts/reset"
            | "/api/accounts/reset-all"
            | "/api/accounts/pause"
            | "/api/accounts/unlink",
        ) => Member(Api::change_account),
        _ => return gateway::route(is_post, path),
    })
}

/// Whether `path` is asked by the terminal client, which has no cookie and no page.
pub fn is_for_computers(path: &str) -> bool {
    path.starts_with("/device/") || gateway::is_of_it(path)
}

/// Whether its work ends when its client leaves.
pub fn ends_with_its_client(path: &str) -> bool {
    gateway::ends_with_its_computer(path) || voice::is_work(path)
}

/// How long to wait for a body of `length` bytes.
pub fn patience(path: &str, length: usize) -> Patience {
    if gateway::is_of_it(path) || is_file(path) {
        gateway::patience(path, length)
    } else {
        Patience::new(Duration::from_secs(10), Duration::from_secs(5))
    }
}

/// Whether `path` takes a file as it is, and not JSON.
pub fn is_file(path: &str) -> bool {
    is_picture(path) || is_recording(path) || upload::is_upload(path)
}

/// Whether what is sent to `path` has a query.
pub fn takes_query(path: &str) -> bool {
    is_form(path) || upload::is_upload(path)
}

/// Whether `path` takes a picture as it is, and not JSON.
pub fn is_picture(path: &str) -> bool {
    path == image::PATH
}

/// Whether a page's own form sends `path`: with a query, and with nothing in its body.
pub fn is_form(path: &str) -> bool {
    path == shared::SIGN_OUT
}

/// Whether nothing in the body of `path` counts.
pub fn needs_no_body(path: &str) -> bool {
    is_form(path) || gateway::needs_no_body(path)
}

/// The most bytes a request for `path` may send, or `None` when this program does not answer it.
pub fn largest_body(is_post: bool, path: &str) -> Option<usize> {
    if is_post && is_picture(path) {
        return Some(image::LARGEST);
    }
    if is_post && upload::is_upload(path) {
        return Some(upload::LARGEST);
    }
    route(is_post, path).map(|_| match path {
        "/api/files/save" | "/api/artifacts/create" | "/api/artifacts/save" => LARGEST_EDIT,
        "/api/files/create" => LARGEST_FILE,
        _ if is_recording(path) => voice::LARGEST,
        _ if gateway::is_of_it(path) => gateway::largest_body(path),
        _ if is_for_computers(path) => LARGEST_DEVICE_BODY,
        _ => LARGEST_BODY,
    })
}

/// What is said to a body that ends too early, or does not come in time.
pub fn not_whole(path: &str, is_slow: bool) -> Said {
    if is_picture(path) {
        image::not_whole(is_slow)
    } else if is_recording(path) {
        voice::not_whole(is_slow)
    } else if upload::is_upload(path) {
        upload::not_whole(is_slow)
    } else {
        unreadable(path)
    }
}

/// What is said to a body that is not what is sent here.
fn unreadable(path: &str) -> Said {
    if gateway::is_call(path) {
        return gateway::no_call();
    }
    if gateway::research::is_look_up(path) {
        return gateway::research::invalid();
    }
    let words = match path {
        "/api/files/create" => "Invalid workspace upload.",
        _ if path.starts_with("/device/") => "invalid_request",
        _ => "Invalid request.",
    };
    Said::error(StatusCode::BAD_REQUEST, words)
}

pub struct Api {
    access: Arc<Access>,
    consent: Consent,
    devices: Devices,
    usage: Arc<Usage>,
    settings: Choices,
    settled: Settled,
    diagnostics: diagnostics::Diagnostics,
    chats: Arc<Files>,
    artifacts: Artifacts,
    hosting: sites::Hosting,
    shown: Shown,
    /// Is there while the site serves its owners alone.
    maintenance: PathBuf,
    discord: Option<Provider>,
    google: Option<Provider>,
    exchange: Exchange,
    /// The origin of the page when it is hosted apart, else "".
    page: String,
    /// What the site's own pages may load.
    policy: String,
    link: Arc<Link>,
    /// Where model calls go.
    model: Arc<Model>,
    look_ups: gateway::research::LookUps,
    /// Spotify for the accounts that link it, when the site offers that.
    music: Option<spotify::Music>,
    under_way: Semaphore,
    places: places::Places,
    /// The model with which clients find speech, once it was read.
    finder: Mutex<Option<gateway::voice::Finder>>,
    /// Speech, when there is some here.
    speech: Option<Arc<Speech>>,
    room: Rooms,
    uploads: Arc<image::Uploads>,
    /// The same for files of any kind.
    sent_files: Arc<image::Uploads>,
    /// Pictures that are decoded now: each takes much memory.
    decoding: Arc<Semaphore>,
    chats_open: Arc<gateway::chat::Open>,
    /// Threads that send downloads.
    downloads: Arc<Semaphore>,
    walks: Walks,
    /// The accounts that are sent a large download now. A slow reader keeps its place for as long as
    /// it reads.
    large: Walks,
    /// The accounts whose sites are built now, each of which may take much memory.
    builds: Walks,
    /// The requests of accounts.
    life: Arc<Life>,
    /// Pages that follow a request.
    pages: Arc<Semaphore>,
    /// Whether accounts have workspaces, once that was asked.
    has_workspaces: AtomicBool,
}

/// Where the traffic of commands is counted: with the account's uploads and downloads.
struct Traffic {
    usage: Arc<Usage>,
    access: Arc<Access>,
}

impl Books for Traffic {
    fn carried(&self, profile: &str, up: i64, down: i64) -> anyhow::Result<Option<String>> {
        let is_owner = || self.access.is_owner(profile);
        self.usage.carried(profile, (up, down), is_owner)
    }
}

impl Api {
    pub fn new(
        accounts: Accounts,
        page: String,
        policy: String,
        most: usize,
        link: Arc<Link>,
    ) -> anyhow::Result<Self> {
        let db = |about, file, seconds| Db::of(about, file, Duration::from_secs(seconds));
        let access = Arc::new(Access {
            db: db(About::Access, accounts.access, 5),
            patterns: accounts.patterns.try_into()?,
            is_local: accounts.local,
        });
        let usage = Arc::new(Usage {
            db: db(About::Usage, accounts.usage, 10),
            limits: accounts.limits,
            actor: ON_THE_PAGE,
        });
        let speech = accounts
            .speech
            .map(|told| Speech::new(told, accounts.profiles.clone(), Arc::clone(&link)));
        if let Some(speech) = &speech {
            tokio::spawn(Arc::clone(speech).keep_ready());
        }
        let chats = Arc::new(Files::new(accounts.profiles));
        let stores = Stores {
            access: Arc::clone(&access),
            chats: Arc::clone(&chats),
            usage: Arc::clone(&usage),
            maintenance: accounts.maintenance.clone(),
        };
        let roots = authorities(&accounts.certificates).map_err(anyhow::Error::msg)?;
        let owners = Arc::clone(&access);
        let engines = Engines::new(
            Arc::new(System::new(roots.clone())?),
            Arc::new(move |profile| owners.is_owner(profile)),
            Arc::new(Traffic {
                usage: Arc::clone(&usage),
                access: Arc::clone(&access),
            }),
        );
        Ok(Self {
            life: Life::new(Arc::clone(&link), stores, accounts.slots, engines),
            access,
            consent: Consent {
                db: db(About::Consent, accounts.consent, 5),
                version: accounts.terms,
            },
            devices: Devices(db(About::Devices, accounts.devices, 5)),
            usage,
            settings: accounts.settings,
            settled: accounts.profile,
            diagnostics: diagnostics::Diagnostics::new(accounts.diagnostics, roots.clone())?,
            chats,
            artifacts: Artifacts(db(About::Artifacts, accounts.artifacts, 10)),
            hosting: sites::Hosting::new(accounts.sites),
            shown: Shown::new(accounts.shown)?,
            maintenance: accounts.maintenance,
            exchange: Exchange::new(
                roots.clone(),
                accounts.user_agent,
                Google {
                    issuers: accounts.google_issuers,
                    pictures: accounts.google_pictures,
                },
                accounts.discord_pictures,
            )?,
            discord: accounts.discord,
            google: accounts.google,
            page,
            policy,
            link,
            model: Arc::new(accounts.model.try_into()?),
            look_ups: gateway::research::LookUps::new(accounts.research),
            music: accounts
                .spotify
                .map(|told| spotify::Music::new(told, roots))
                .transpose()?,
            under_way: Semaphore::new(most),
            places: places::Places::default(),
            finder: Mutex::default(),
            speech,
            chats_open: Arc::default(),
            room: Rooms::default(),
            uploads: Arc::default(),
            sent_files: Arc::new(upload::uploads()),
            decoding: Arc::new(Semaphore::new(image::DECODED_AT_ONCE)),
            downloads: Arc::new(Semaphore::new(most)),
            walks: Walks::default(),
            large: Walks::default(),
            builds: Walks::default(),
            pages: Arc::new(Semaphore::new(most)),
            has_workspaces: AtomicBool::new(false),
        })
    }

    /// Has the requests of accounts change their sites here.
    pub fn serves_requests(self: &Arc<Self>) {
        let sites: Weak<Self> = Arc::downgrade(self);
        self.life.engines.with_sites(sites);
    }

    /// Waits until nothing is under way that a restart would lose.
    pub async fn settle(&self) {
        if let Some(music) = &self.music {
            music.finish().await;
        }
    }

    /// Room for the body of a request, `request` in the log. Before a large one is read, or any of a
    /// computer, it is looked at who asks. What `Turned` says is the answer, and the body is not read.
    pub async fn takes(
        self: &Arc<Self>,
        wanted: &Wanted,
        length: usize,
        request: &str,
    ) -> Result<Place, Turned> {
        let is_wrong = wanted.call.as_ref().is_some_and(|call| call.is_wrong);
        if is_file(&wanted.path) {
            let (api, wanted) = (Arc::clone(self), wanted.clone());
            let request = request.to_owned();
            let taken = spawn_blocking(move || {
                if upload::is_upload(&wanted.path) {
                    api.takes_file(&wanted, length, &request)
                } else if is_recording(&wanted.path) {
                    api.takes_recording(&wanted, length)
                } else {
                    api.takes_picture(&wanted, length)
                }
            });
            return taken.await.map_err(Halt::from)?;
        }
        let is_from_computer = gateway::is_of_it(&wanted.path);
        let is_known_first = is_from_computer || wanted.path == CREATE;
        if is_wrong && !is_known_first {
            let said = unreadable(&wanted.path);
            return Err(Turned::Said(said.into(), String::new()));
        }
        let is_small = length <= LARGEST_BODY;
        if !is_wrong && (length == 0 || is_small && !is_from_computer) {
            return Ok(Place::default());
        }
        let (api, wanted, request) = (Arc::clone(self), wanted.clone(), request.to_owned());
        spawn_blocking(move || {
            let call = wanted.call.as_deref().ok_or_else(Halt::misplaced)?;
            let turned = |said: Said, account| Err(Turned::Said(said.into(), account));
            let account = if is_from_computer {
                match api.known(&call.bearer, &request)? {
                    Ok(computer) => computer.profile,
                    Err((said, account)) => {
                        let is_bare = gateway::is_bare(&wanted.path);
                        let said = if is_bare {
                            said
                        } else {
                            files::shown_to(call, said)
                        };
                        return turned(said, account);
                    }
                }
            } else {
                match api.may_send(&wanted, call)? {
                    Ok(account) => account,
                    Err((said, account)) => return turned(said, account),
                }
            };
            if is_wrong {
                let is_speech = wanted.path == gateway::voice::SPEECH;
                let first = is_speech.then(|| api.without_voice()).flatten();
                let said = first.map(|said| files::shown_to(call, said));
                return turned(said.unwrap_or_else(|| unreadable(&wanted.path)), account);
            }
            if is_small {
                return Ok(Place::default());
            }
            let is_call = gateway::is_call(&wanted.path);
            let room = if is_call {
                &api.room.calls
            } else {
                &api.room.files
            };
            let place = room.enter(account.clone(), api.access.is_owner(&account)?);
            place.ok_or(Turned::NoRoom(account))
        })
        .await
        .map_err(Halt::from)?
    }

    /// Answers a request, `request` in the log, on a thread that may wait for a file. It goes on when
    /// the client leaves, so that nothing stays half done.
    ///
    /// The other half is the account of whoever asked, or "", for the log.
    pub async fn answer(
        self: &Arc<Self>,
        wanted: &Wanted,
        body: Bytes,
        request: &str,
    ) -> (Answer, String) {
        let (answer, account) = self.answer_of_part(wanted, body, request).await;
        let answer = match answer {
            // Its chats are not opened, whoever put something else in their place.
            Err(Halt(why)) if why.is::<Refused>() => {
                let words = "Your chats could not be read.";
                Ok(Said::error(StatusCode::INTERNAL_SERVER_ERROR, words))
            }
            answer => answer,
        };
        (answer, account)
    }

    async fn answer_of_part(
        self: &Arc<Self>,
        wanted: &Wanted,
        body: Bytes,
        request: &str,
    ) -> (Answer, String) {
        if gateway::is_call(&wanted.path) {
            return self.call(wanted, body, request).await;
        }
        if wanted.path == gateway::voice::SPEECH {
            return self.speech(wanted, &body, request).await;
        }
        if gateway::research::is_look_up(&wanted.path) {
            return self.look_up(wanted, &body, request).await;
        }
        if voice::is_work(&wanted.path) {
            return self.voice_of_page(wanted, body, request).await;
        }
        if is_picture(&wanted.path) {
            return self.picture(wanted, body, request).await;
        }
        if upload::is_upload(&wanted.path) {
            return self.file_sent(wanted, body, request).await;
        }
        let (api, wanted, request) = (Arc::clone(self), wanted.clone(), request.to_owned());
        let done = spawn_blocking(move || {
            let Ok(_permit) = api.under_way.try_acquire() else {
                return (Ok(too_many()), String::new());
            };
            let account = OnceCell::new();
            let answer = api.answer_now(&wanted, &body, &request, &account);
            (answer, account.into_inner().unwrap_or_default())
        });
        done.await
            // What a panic says may hold part of a request: its place is in the log already.
            .unwrap_or_else(|_| {
                let panicked = Halt(anyhow::anyhow!("it panicked"));
                (Err(panicked), String::new())
            })
    }

    fn answer_now(
        &self,
        wanted: &Wanted,
        body: &[u8],
        request: &str,
        account: &OnceCell<String>,
    ) -> Answer {
        let call = wanted.call.as_ref().ok_or_else(Halt::misplaced)?;
        let route = route(call.length.is_some(), &wanted.path).ok_or_else(Halt::misplaced)?;
        let read = match call.length {
            None | Some(0) => Ok(Map::new()),
            Some(_) if body.len() <= LARGEST_BODY => {
                serde_json::from_slice(body).map_err(anyhow::Error::from)
            }
            // As values many small ones would take many times their bytes, in Python as well.
            Some(_) => Known::read(body, &files::FIELDS)
                .map_err(anyhow::Error::from)
                .and_then(|body| Ok(gateway::with_report(body)?)),
        };
        let is_wrong = read.is_err();
        let asked = Asked {
            wanted,
            call,
            body: read.unwrap_or_default(),
            request,
            account,
        };
        if is_wrong {
            // Who asks comes first where it does before the body, too.
            let refused = match route {
                Route::Computer(_) => self.computer(&asked)?.err(),
                Route::Member(_) if wanted.path == CREATE => self.member(&asked)?.err(),
                _ => None,
            };
            return Ok(refused.unwrap_or_else(|| unreadable(&wanted.path)));
        }
        match route {
            Route::Anyone(answer) => answer(self, &asked),
            Route::Computer(answer) => match self.computer(&asked)? {
                Ok(computer) => answer(self, &asked, &computer.profile),
                Err(refused) => Ok(refused),
            },
            Route::Member(answer) => match self.member(&asked)? {
                Ok(user) => answer(self, &asked, &user),
                Err(refused) => Ok(refused),
            },
        }
    }

    /// Who is signed in and accepted the terms, or the answer to anyone else.
    fn member(&self, asked: &Asked<'_>) -> anyhow::Result<Result<Identity, Said>> {
        let Some(user) = self.identity(asked)? else {
            return Ok(Err(Said::error(StatusCode::UNAUTHORIZED, SIGN_IN_FIRST)));
        };
        Ok(match self.refusal(&user)? {
            Some(refused) => Err(refused),
            None => Ok(user),
        })
    }

    /// Who is signed in, with a provider the site still has.
    fn identity(&self, asked: &Asked<'_>) -> anyhow::Result<Option<Identity>> {
        let user = self.access.session(&asked.session())?;
        if let Some(user) = &user {
            asked.account.get_or_init(|| user.profile.clone());
        }
        Ok(self.with_provider(user))
    }

    /// Whether the browser is still signed in to the same account.
    fn is_still(&self, asked: &Asked<'_>, user: &Identity) -> anyhow::Result<bool> {
        let now = self.identity(asked)?;
        Ok(now.is_some_and(|now| now.profile == user.profile))
    }

    /// Who is signed in with what is kept of a browser's cookie.
    fn browser(&self, session: &str) -> anyhow::Result<Option<Identity>> {
        Ok(self.with_provider(self.access.session(session)?))
    }

    fn with_provider(&self, user: Option<Identity>) -> Option<Identity> {
        user.filter(|user| self.access.is_local || self.provider(user.provider()).is_some())
    }

    /// Why someone who is signed in may not use the site now.
    fn refusal(&self, user: &Identity) -> anyhow::Result<Option<Said>> {
        if !self.consent.accepted(&user.profile)? {
            let terms = json!({"error": TERMS_FIRST, "terms": true});
            return Ok(Some(Said::json(StatusCode::FORBIDDEN, &terms)));
        }
        Ok(self.turns_away(&user.profile)?.then(closed))
    }

    /// Whether one of an account's sign-ins may still use the site.
    fn may_enter(&self, profile: &str) -> anyhow::Result<bool> {
        Ok(self.access.approved(profile)? || self.access.is_owner(profile)?)
    }

    /// Whether an account is refused because the site is closed for maintenance.
    fn turns_away(&self, profile: &str) -> anyhow::Result<bool> {
        Ok(is_closed(&self.maintenance) && !self.access.is_owner(profile)?)
    }

    fn provider(&self, name: &str) -> Option<&Provider> {
        match name {
            "google" => self.google.as_ref(),
            "discord" => self.discord.as_ref(),
            _ => None,
        }
    }

    /// What only the Python server's memory holds.
    fn ask(&self, question: Question<'_>) -> anyhow::Result<Value> {
        let answer = Handle::current().block_on(self.link.ask(question));
        let answer = answer.ok_or_else(|| anyhow::anyhow!("no answer from the Python server"))?;
        Ok(serde_json::from_slice(&answer)?)
    }

    /// The public status, with everyone else who asks for it now.
    fn status(&self) -> anyhow::Result<Value> {
        let status = Handle::current().block_on(self.link.status());
        let status = status.ok_or_else(|| anyhow::anyhow!("no answer from the Python server"))?;
        Ok(self.with_line(serde_json::from_slice(&status)?))
    }

    /// The public status with the line in it, which the Python server does not have.
    fn with_line(&self, mut status: Value) -> Value {
        let line = self.life.line.shown("");
        status["line"] = json!({
            "slots": line.slots, "running": line.running, "waiting": line.waiting,
        });
        status
    }

    /// The same for someone who is not known.
    pub async fn public_status(&self) -> Option<Bytes> {
        let status = serde_json::from_slice(&self.link.status().await?).ok()?;
        Some(pyjson::dumps(&self.with_line(status)).into())
    }

    /// The requests of accounts, for what the Python server asks about them.
    pub fn requests_of_accounts(&self) -> &Arc<Life> {
        &self.life
    }

    fn settings(&self, user: &Identity) -> Map<String, Value> {
        settings::read(&self.chats.profiles.join(&user.profile), &self.settings)
    }

    /// The folder of an account.
    fn folder_of(&self, user: &Identity) -> PathBuf {
        self.chats.profiles.join(&user.profile)
    }

    /// Signs one browser out. The session closes first, so that nothing it sends meanwhile
    /// outlives the sign-out.
    fn end_session(&self, profile: &str, session: &str) -> Result<(), Halt> {
        self.access.close(session)?;
        self.life.end_session(profile, session);
        Ok(())
    }
}

/// What is said when as many requests are answered as there may be connections.
fn too_many() -> Said {
    let words = gateway::TEXTS.at("busy").words();
    Said::error(StatusCode::SERVICE_UNAVAILABLE, words)
}

/// What someone is told whom the site turns away for now.
fn closed() -> Said {
    Said::error(StatusCode::SERVICE_UNAVAILABLE, MAINTENANCE)
}

/// What the page calls an account: it says nothing of whose it is or where it is kept.
fn subject(user: &Identity) -> String {
    hashed(&format!("web-ui:{}", user.profile))[..16].to_owned()
}
