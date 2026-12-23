//! What the terminal client asks with its computer's access token: `webchat/gateway*.py` in Rust.
//!
//! A cookie counts for nothing here, and a page of a browser never gets a token. Each request is
//! let in by the computer's sign-in and by how its account stands now.

mod calls;
pub mod chat;
mod messages;
mod recent;
mod reports;
pub mod research;
pub mod voice;
mod words;

use std::{
    sync::{Arc, atomic::AtomicBool},
    time::Duration,
};

use bytes::Bytes;
use http::{Method, StatusCode};
use jarvis_contracts::Json;
use jarvis_program::log::{Event, Level, Outcome};
use serde_json::{Map, Value, json};
use tokio::{
    io::{AsyncRead, AsyncWrite},
    runtime::Handle,
    sync::Semaphore,
    task::spawn_blocking,
};

use super::{
    Answer, Api, Asked, Halt, LARGEST_BODY as LARGEST_SMALL, MAINTENANCE, Route, Said, files,
    room::Patience, spotify,
};
use crate::{door::Wanted, socket::Socket, store::devices::Holder, told};

pub(super) use reports::whole as with_report;

const PREFIX: &str = "/gateway/v1/";
pub const USAGE: &str = "/gateway/v1/usage";
const MODELS: &str = "/gateway/v1/models";
pub const CHAT: &str = "/gateway/v1/chat/ws";
const COMPLETIONS: &str = "/gateway/v1/chat/completions";
pub const DELETE_IF_CURRENT: &str = "/gateway/v1/workspace/delete-if-current";
/// A file of 50 MB as Base64, and what is around it.
pub const LARGEST_BODY: usize = 68 * 1024 * 1024;
/// A conversation with its pictures.
pub const LARGEST_CALL: usize = jarvis_contracts::LIMITS
    .at("model_call")
    .at("bytes")
    .whole();
const SITES_CREATE: &str = "/gateway/v1/sites/create";
const SITES_UPDATE: &str = "/gateway/v1/sites/update";
const SITES_DELETE: &str = "/gateway/v1/sites/delete";
const SPOTIFY_ACTION: &str = "/gateway/v1/spotify/action";
const NO_CALL: &str = "invalid_request";
pub(super) const TEXTS: Json = jarvis_contracts::TEXTS.at("gateway");

/// Whether an account may use Jarvis from a computer now.
#[derive(Clone, Copy, Debug, PartialEq)]
pub enum Standing {
    Ok,
    /// It is no longer approved.
    Revoked,
    /// The terms changed since it accepted them.
    Terms,
    Maintenance,
    Paused,
}

/// Whether `path` is of the gateway.
pub fn is_of_it(path: &str) -> bool {
    path.starts_with(PREFIX)
}

/// Whether an answer has only the headers a computer needs.
pub fn is_bare(path: &str) -> bool {
    matches!(path, USAGE | MODELS | COMPLETIONS) || research::is_look_up(path)
}

/// Whether nothing in its body counts.
pub fn needs_no_body(path: &str) -> bool {
    matches!(
        path.strip_prefix(PREFIX),
        Some("spotify/connect" | "spotify/disconnect")
    )
}

/// Whether it is asked for a WebSocket.
pub fn is_socket(path: &str) -> bool {
    matches!(path, CHAT | voice::LISTEN | voice::WAKE_LISTEN)
}

/// Whether it is a model call, which ends when its computer leaves.
pub fn is_call(path: &str) -> bool {
    path == COMPLETIONS
}

/// Whether its work ends when its computer leaves.
pub fn ends_with_its_computer(path: &str) -> bool {
    is_call(path) || path == voice::SPEECH || research::is_look_up(path)
}

/// The most bytes a request for `path` may send.
pub fn largest_body(path: &str) -> usize {
    match path {
        COMPLETIONS => LARGEST_CALL,
        voice::SPEECH => voice::LARGEST_BODY,
        SITES_CREATE | SITES_UPDATE | SITES_DELETE => LARGEST_SMALL,
        SPOTIFY_ACTION => spotify::LARGEST_BODY,
        _ if research::is_look_up(path) => research::LARGEST_BODY,
        _ => LARGEST_BODY,
    }
}

/// How long to wait for a body of `length` bytes. A model call and a look-up may pause for longer.
pub fn patience(path: &str, length: usize) -> Patience {
    let is_patient = is_call(path) || research::is_look_up(path);
    let (least, pause) = if is_patient { (60, 60) } else { (15, 5) };
    Patience::for_length(
        length,
        Duration::from_secs(least),
        Duration::from_secs(pause),
    )
}

/// What is said to a computer that asks for the model in another way than it is asked for.
pub fn no_route() -> Said {
    let error = json!({"error": {"message": "No such route.", "type": "not_found"}});
    Said::json(StatusCode::NOT_FOUND, &error)
}

/// What is said to a body that is no model call, or does not come.
pub fn no_call() -> Said {
    let words = TEXTS.at("no_call").words();
    let error = json!({"error": {"message": words, "type": NO_CALL}});
    Said::json(StatusCode::BAD_REQUEST, &error)
}

/// What is said when there is no room for the body of a request. A model call hears that it did not
/// begin, so its computer tries again.
pub fn no_room(path: &str) -> Said {
    let words = TEXTS.at("busy").words();
    if is_call(path) {
        let error = json!({"error": {"message": words, "type": "busy"}});
        return calls::not_started(Said::json(StatusCode::SERVICE_UNAVAILABLE, &error));
    }
    let mut said = Said::error(StatusCode::TOO_MANY_REQUESTS, words);
    said.extra
        .push(("Retry-After", calls::BUSY_RETRY.to_owned()));
    said
}

/// What is said to who asks for a chat without a plain handshake.
const NO_HANDSHAKE: Json = TEXTS.at("no_handshake");

pub(super) fn route(is_post: bool, path: &str) -> Option<Route> {
    let name = path.strip_prefix(PREFIX)?;
    Some(Route::Computer(match (is_post, name) {
        (false, "usage") => Api::own_usage,
        (false, "models") => Api::models,
        // `Api::answer` has it answered elsewhere.
        (true, _) if research::is_look_up(path) => |_, _, _| Err(Halt::misplaced()),
        (true, "chat/completions" | "speech") => |_, _, _| Err(Halt::misplaced()),
        // A plain handshake is answered elsewhere, too.
        (false, "chat/ws") => |_, _, _| {
            let error =
                json!({"error": {"message": NO_HANDSHAKE.words(), "type": "invalid_request"}});
            Ok(Said::json(StatusCode::BAD_REQUEST, &error))
        },
        (false, "listen" | "wake-listen") => |api, asked, _| Ok(api.no_handshake(asked)),
        (false, "spotify/status") => Api::spotify_status,
        (true, "spotify/connect") => Api::spotify_connect,
        (true, "spotify/disconnect") => Api::spotify_disconnect,
        (true, "spotify/action") => Api::spotify_action,
        (false, "wake") => Api::wake_info,
        (false, "vad/model") => Api::vad_model,
        (false, "sites") => Api::sites,
        (true, "sites/create") => Api::create_site,
        (true, "sites/update") => Api::change_site,
        (true, "sites/delete") => Api::delete_site,
        (false, "workspace/files") => |api, asked, profile| api.files(asked, profile, true),
        (false, "workspace/file") => Api::file_with_report,
        (false, "workspace/download") => Api::download,
        (true, "workspace/create") => Api::create_or_build,
        (true, "workspace/update") => Api::update_or_build,
        (true, "workspace/rename") => Api::rename_no_page,
        (true, "workspace/delete" | "workspace/delete-if-current") => Api::delete_file,
        _ => return None,
    }))
}

/// A socket that is let in.
pub enum Opened {
    Chat(chat::Chat),
    Voice(voice::Voice),
}

impl Opened {
    /// Serves it until it is over. `requests` counts each model call.
    pub async fn serve<S>(self, client: Socket<S>, requests: &Semaphore)
    where
        S: AsyncRead + AsyncWrite + Unpin + Send,
    {
        match self {
            Self::Chat(chat) => chat.serve(client, requests).await,
            Self::Voice(voice) => voice.serve(client).await,
        }
    }
}

/// Whose socket it is.
struct Guest {
    api: Arc<Api>,
    bearer: String,
    request: String,
    account: String,
    is_owner: bool,
}

impl Api {
    /// Lets a computer or the page have a socket, or says why not, or leaves it to the Python server.
    /// With the account.
    pub async fn open(
        self: &Arc<Self>,
        wanted: &Wanted,
        request: String,
    ) -> (Result<Opened, Result<Said, Halt>>, String) {
        if super::is_socket(&wanted.path) {
            return self.open_for_page(wanted, request).await;
        }
        let is_chat = wanted.path == CHAT;
        let Some(call) = &wanted.call else {
            return (Err(Err(Halt::misplaced())), String::new());
        };
        let (api, bearer) = (Arc::clone(self), call.bearer.clone());
        let named = request.clone();
        let known = spawn_blocking(move || {
            let known = api.known(&bearer, &named)?;
            let is_owner = match &known {
                Ok(computer) => api.access.is_owner(&computer.profile)?,
                Err(_) => false,
            };
            anyhow::Ok(known.map(|computer| (computer.profile, is_owner)))
        });
        let (account, is_owner) = match known.await {
            Ok(Ok(Ok(known))) => known,
            Ok(Ok(Err((said, account)))) => return (Err(Ok(said)), account),
            Ok(Err(error)) => return (Err(Err(error.into())), String::new()),
            Err(error) => return (Err(Err(error.into())), String::new()),
        };
        let opened = if is_chat && self.model.is_none() {
            Err(Err(Halt::HandOn)) // a test stands in for the model, in Python
        } else if is_chat {
            let guest = Guest {
                api: Arc::clone(self),
                bearer: call.bearer.clone(),
                request,
                account: account.clone(),
                is_owner,
            };
            guest.chat(call.abilities).map(Opened::Chat).map_err(Ok)
        } else {
            let speaker = voice::Speaker {
                api: Arc::clone(self),
                pass: voice::Pass::Computer(call.bearer.clone()),
                request,
                account: account.clone(),
            };
            let voice = speaker.voice(wanted.path == voice::WAKE_LISTEN, &call.query);
            voice.await.map(Opened::Voice)
        };
        (opened, account)
    }

    /// How an account stands, in the order the reasons are told.
    pub(super) fn standing(&self, profile: &str) -> anyhow::Result<Standing> {
        Ok(if !self.access.approved(profile)? {
            Standing::Revoked
        } else if !self.consent.accepted(profile)? {
            Standing::Terms
        } else if self.turns_away(profile)? {
            Standing::Maintenance
        } else if self.usage.paused(profile)? {
            Standing::Paused
        } else {
            Standing::Ok
        })
    }

    /// The account whose computer has this access token, if it may ask for something now.
    pub(super) fn may_use(&self, access: &str) -> anyhow::Result<Option<String>> {
        Ok(match self.devices.check(access)? {
            Some(computer) if self.standing(&computer.profile)? == Standing::Ok => {
                Some(computer.profile)
            }
            _ => None,
        })
    }

    /// The computer that asks, or why it gets nothing.
    pub(super) fn computer(&self, asked: &Asked<'_>) -> anyhow::Result<Result<Holder, Said>> {
        Ok(match self.known(&asked.call.bearer, asked.request)? {
            Ok(computer) => {
                asked.account.get_or_init(|| computer.profile.clone());
                Ok(computer)
            }
            Err((said, account)) => {
                if !account.is_empty() {
                    asked.account.get_or_init(|| account);
                }
                Err(for_a_page(asked, said))
            }
        })
    }

    /// The computer with an access token, or why it gets nothing and which account it is of.
    pub(super) fn known(
        &self,
        bearer: &str,
        request: &str,
    ) -> anyhow::Result<Result<Holder, (Said, String)>> {
        let refused = |account: Option<&String>, status, kind, words| {
            told::refused(request, account, "gateway-call", kind);
            Said::json(status, &json!({"error": {"message": words, "type": kind}}))
        };
        let Some(computer) = self.devices.check(bearer)? else {
            let words = TEXTS.at("sign_in").words();
            let mut said = refused(None, StatusCode::UNAUTHORIZED, "invalid_token", words);
            let why = "Bearer error=\"invalid_token\"".to_owned();
            said.extra.push(("WWW-Authenticate", why));
            return Ok(Err((said, String::new())));
        };
        let (status, kind, words) = match self.standing(&computer.profile)? {
            Standing::Ok => return Ok(Ok(computer)),
            Standing::Revoked => {
                self.devices.end(&computer.id)?;
                let words = TEXTS.at("revoked").words();
                (StatusCode::UNAUTHORIZED, "invalid_token", words)
            }
            Standing::Terms => (StatusCode::FORBIDDEN, "terms", TEXTS.at("terms").words()),
            Standing::Paused => (StatusCode::FORBIDDEN, "paused", TEXTS.at("paused").words()),
            Standing::Maintenance => (StatusCode::SERVICE_UNAVAILABLE, "maintenance", MAINTENANCE),
        };
        let said = refused(Some(&computer.profile), status, kind, words);
        Ok(Err((said, computer.profile)))
    }

    /// The model that answers, without its name or anything only the server needs.
    fn models(&self, asked: &Asked<'_>, profile: &str) -> Answer {
        let model = self.model.as_ref().ok_or_else(Halt::misplaced)?;
        let listed = Handle::current().block_on(async {
            let begins = AtomicBool::default(); // it costs nothing
            let asked = model.ask(Method::GET, "/models", Bytes::new(), &begins);
            let mut reply = asked.await.ok()?;
            let content = reply.rest().await.ok().filter(|_| !reply.is_refusal())?;
            model.keep(reply);
            let listed: Map<String, Value> = serde_json::from_slice(&content).ok()?;
            let data = listed.get("data").cloned().unwrap_or_else(|| json!([]));
            Some(data).filter(|data| !data.is_null())
        });
        let Some(listed) = listed else {
            failure(asked.request, profile, None);
            let words = TEXTS.at("model_silent").words();
            let body = json!({"error": {"message": words, "type": "upstream"}});
            return Ok(Said::json(StatusCode::BAD_GATEWAY, &body));
        };
        let mut data = Vec::new();
        if let Some(first) = listed.get(0).and_then(Value::as_object) {
            let mut entry = json!({"id": "jarvis", "object": "model", "display_name": "Jarvis"});
            for name in ["status", "context_length"] {
                if let Some(value) = first.get(name) {
                    entry[name] = value.clone();
                }
            }
            let reads = first
                .get("architecture")
                .and_then(|of| of.get("input_modalities"))
                .and_then(Value::as_array);
            // The client sends pictures only to a model that sees.
            let sees = reads.is_some_and(|reads| reads.contains(&json!("image")));
            entry["vision"] = sees.into();
            data.push(entry);
        }
        let body = json!({"object": "list", "data": data});
        Ok(Said::json(StatusCode::OK, &body))
    }

    /// The account's tier and what it used, for `jarvis usage`.
    fn own_usage(&self, _: &Asked<'_>, profile: &str) -> Answer {
        let mut used = self.usage.of(profile, || self.access.is_owner(profile))?;
        used["warn_at"] = self.usage.limits.warn_at.into();
        Ok(Said::json(StatusCode::OK, &used))
    }
}

/// A refusal as `_workspace` sends one: a browser that was sent here keeps its page.
fn for_a_page(asked: &Asked<'_>, said: Said) -> Said {
    if is_bare(&asked.wanted.path) {
        said
    } else {
        files::shown(asked, said)
    }
}

/// Logs that the model server gave no good answer, with the status it had.
fn failure(request: &str, account: &str, status: Option<u16>) {
    let line = Event::new(Level::Warning, "web.refused", "The model server failed")
        .request(request)
        .code("account", account)
        .code("what", "gateway-call")
        .code("reason", "upstream")
        .outcome(Outcome::Failed);
    match status {
        Some(status) => line.count("status", status.into()).write(),
        None => line.write(),
    }
}
