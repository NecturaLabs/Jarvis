//! Files as they are: one for a message, one for the workspace of the page, and one that a computer sends.
//!
//! Whether an account may send one now is decided before its body is read. A file only comes to be, and none is
//! replaced, so it may come while a request of the account runs.

use std::sync::Arc;

use bytes::Bytes;
use http::StatusCode;
use jarvis_contracts::{Json, LIMITS, TEXTS};
use jarvis_program::log::{Event, Level, Outcome};
use serde_json::{Map, Value, json};
use tokio::task::spawn_blocking;

use super::{
    Answer, Api, Asked, Halt, Said, Turned,
    files::{Access, CREATING, UNAVAILABLE, no},
    gateway,
    image::Uploads,
    room::Place,
    send::bad,
};
use crate::{
    door::{Call, Wanted},
    query::Query,
    store::{access::Identity, inside::Inside, usage::Way},
    workspace::{
        Done, LARGEST_FILE, change,
        looked::{self, Looked, NOT_CHECKED},
        waiting,
    },
};

const FOR_MESSAGE: &str = "/api/attachment";
const TO_FILES: &str = "/api/files/upload";
const FROM_COMPUTER: &str = "/gateway/v1/workspace/upload";
pub const LARGEST: usize = LIMITS.at("attachment").at("bytes").whole();
const _: () = assert!(LARGEST == LARGEST_FILE);
/// How many an account may send within ten minutes. The bytes of an hour have a limit of their own.
const MOST: usize = 120;
/// How many go with one message.
pub const PER_MESSAGE: usize = LIMITS.at("attachment").at("per_message").whole();
const SAID: Json = TEXTS.at("attachment");

/// Whether `path` takes a file of any kind as it is, with its name in the query.
pub fn is_upload(path: &str) -> bool {
    matches!(path, FOR_MESSAGE | TO_FILES | FROM_COMPUTER)
}

/// What is said to a file that takes too long to come, or comes in part.
pub fn not_whole(is_slow: bool) -> Said {
    if is_slow {
        Said::error(StatusCode::REQUEST_TIMEOUT, SAID.at("slow").words())
    } else {
        bad(SAID.at("cut").words())
    }
}

pub fn uploads() -> Uploads {
    Uploads::new(MOST)
}

impl Api {
    /// A place for a file of `length` bytes, or what its sender is told instead.
    pub(super) fn takes_file(
        &self,
        wanted: &Wanted,
        length: usize,
        request: &str,
    ) -> Result<Place, Turned> {
        let call = wanted.call.as_deref().ok_or_else(Halt::misplaced)?;
        let account = match self.sends_file(wanted, call, request)? {
            Ok(account) => account,
            Err((said, account)) => return Err(Turned::Said(said.into(), account)),
        };
        let turned = |said: Said| Turned::Said(said.into(), account.clone());
        if !self.has_workspaces()? {
            return Err(turned(no(UNAVAILABLE)));
        }
        if length > LARGEST {
            let words = SAID.at("large").words();
            return Err(turned(Said::error(StatusCode::PAYLOAD_TOO_LARGE, words)));
        }
        let channel = channel(&wanted.path);
        let bytes = i64::try_from(length).unwrap_or(i64::MAX);
        if let Some(refused) = self.meter_of(channel, &account, Way::Up, bytes, false)? {
            return Err(turned(refused));
        }
        let upload = self.sent_files.admit(&account, std::time::Instant::now());
        let upload = upload.map_err(|why| {
            turned(Said::error(
                StatusCode::TOO_MANY_REQUESTS,
                SAID.at(why).words(),
            ))
        })?;
        let is_owner = self.access.is_owner(&account)?;
        let place = self.room.files.enter(account.clone(), is_owner);
        let place = place.ok_or(Turned::NoRoom(account))?;
        Ok(place.with(upload))
    }

    /// The account that sends a file, or the answer to someone who may not.
    fn sends_file(
        &self,
        wanted: &Wanted,
        call: &Call,
        request: &str,
    ) -> anyhow::Result<Result<String, (Said, String)>> {
        if wanted.path != FROM_COMPUTER {
            return self.may_send(wanted, call);
        }
        let known = self.known(&call.bearer, request)?;
        Ok(known.map(|computer| computer.profile))
    }

    /// Looks at a file that came whole, and keeps it.
    pub(super) async fn file_sent(
        self: &Arc<Self>,
        wanted: &Wanted,
        body: Bytes,
        request: &str,
    ) -> (Answer, String) {
        let (api, wanted, request) = (Arc::clone(self), wanted.clone(), request.to_owned());
        let done = spawn_blocking(move || {
            let Some(call) = wanted.call.as_deref() else {
                return (Err(Halt::misplaced()), String::new());
            };
            // Whoever signed out while it came may keep nothing here.
            match api.sends_file(&wanted, call, &request) {
                Ok(Ok(account)) => {
                    let done = api.keep_file(&wanted.path, call, &account, &body, &request);
                    (done, account)
                }
                Ok(Err((said, account))) => (Ok(said), account),
                Err(error) => (Err(error.into()), String::new()),
            }
        });
        done.await.unwrap_or_else(|_| {
            let panicked = Halt(anyhow::anyhow!("it panicked"));
            (Err(panicked), String::new())
        })
    }

    fn keep_file(
        &self,
        path: &str,
        call: &Call,
        account: &str,
        body: &[u8],
        request: &str,
    ) -> Answer {
        let is_attached = path == FOR_MESSAGE;
        let query = Query::read(&call.query, 1);
        let named = query
            .as_ref()
            .and_then(|query| query.only(if is_attached { "name" } else { "path" }));
        let Some(named) = named.filter(|named| !named.is_empty()) else {
            return Ok(bad(SAID.at("name").words()));
        };
        if path == FROM_COMPUTER && gateway::is_page(change::saved(named)) {
            return Ok(gateway::no_page());
        }
        let bytes = i64::try_from(body.len()).unwrap_or(i64::MAX);
        if let Some(refused) = self.meter_of(channel(path), account, Way::Up, bytes, true)? {
            return Ok(refused);
        }
        let root = match self.workspace(account, false)?.0 {
            Access::Folder(root, _) => root,
            Access::Refused(why) => return Ok(no(why)),
        };
        if path == TO_FILES {
            self.access.did(account, "Uploaded a file");
        }
        let name = waiting::name(named);
        let checked = match self.checked(&name, body, request) {
            Ok(checked) => checked,
            Err(refused) => return Ok(refused),
        };
        let done = if is_attached {
            waiting::keep(&root, &name, checked.bytes(body))
        } else {
            change::create(&root, named, checked.bytes(body), false)
        };
        Ok(match done {
            Ok(mut done) => {
                checked.says(&mut done);
                Said::json(StatusCode::OK, &done.into())
            }
            Err(wrong) if is_attached => {
                not_kept(account, request, &wrong);
                Said::error(
                    StatusCode::INSUFFICIENT_STORAGE,
                    SAID.at("not_kept").words(),
                )
            }
            Err(wrong) => CREATING.of(&wrong),
        })
    }

    /// Looks at what is to be kept, or says why it does not pass.
    pub(super) fn checked(&self, name: &str, bytes: &[u8], request: &str) -> Result<Checked, Said> {
        match looked::keep(name, bytes) {
            Ok(Looked::Fine) => Ok(Checked(None)),
            Ok(Looked::Anew(bytes, words)) => Ok(Checked(Some((bytes, words)))),
            Ok(Looked::Refused(why)) => Err(Said::error(StatusCode::UNSUPPORTED_MEDIA_TYPE, &why)),
            Err(error) => {
                unchecked(request, &error);
                Err(no(NOT_CHECKED))
            }
        }
    }

    /// `/api/attachment/remove`: a file that its user does not send after all.
    pub(super) fn drop_file(&self, asked: &Asked<'_>, user: &Identity) -> Answer {
        let Some(id) = asked.words("file").filter(|id| super::is_id(id)) else {
            return Ok(bad(SAID.at("gone").words()));
        };
        if let Access::Folder(root, _) = self.workspace(&user.profile, false)?.0 {
            let _ = waiting::drop_one(&root, id); // it goes after a day
        }
        Ok(Said::json(StatusCode::OK, &json!({"removed": true})))
    }

    /// The IDs of the files that a message brings, or what is wrong with them.
    fn files_of(body: &Map<String, Value>) -> Result<Vec<String>, Said> {
        let ids = match body.get("files") {
            None | Some(Value::Null) => return Ok(Vec::new()),
            Some(Value::Array(ids)) if ids.len() <= PER_MESSAGE => ids,
            Some(_) => {
                let words = SAID.at("many").words();
                return Err(bad(&words.replace("{most}", &PER_MESSAGE.to_string())));
            }
        };
        let ids = ids
            .iter()
            .map(|id| id.as_str().filter(|id| super::is_id(id)));
        let ids: Option<Vec<_>> = ids.map(|id| id.map(str::to_owned)).collect();
        ids.ok_or_else(|| bad(SAID.at("gone").words()))
    }

    /// Puts the files of a message into the workspace, and names each on a line of its own below the words.
    /// They go back when the message is not taken in, unless `Attached::sent` said that it is.
    pub(super) fn attaches(
        &self,
        body: &Map<String, Value>,
        profile: &str,
    ) -> Result<Result<Attached, Said>, Halt> {
        let ids = match Self::files_of(body) {
            Ok(ids) if ids.is_empty() => return Ok(Ok(Attached::default())),
            Ok(ids) => ids,
            Err(said) => return Ok(Err(said)),
        };
        if !self.has_workspaces()? {
            return Ok(Err(no(UNAVAILABLE)));
        }
        let root = match self.workspace(profile, false)?.0 {
            Access::Folder(root, _) => root,
            Access::Refused(why) => return Ok(Err(no(why))),
        };
        let taken: Done<Vec<String>> = waiting::take(&root, &ids);
        Ok(match taken {
            Ok(paths) => Ok(Attached(Some(Taken { root, ids, paths }))),
            Err(_) => Err(bad(SAID.at("gone").words())),
        })
    }
}

/// How a transfer is counted.
fn channel(path: &str) -> &'static str {
    if path == FROM_COMPUTER { "cli" } else { "web" }
}

/// The files that go with a message.
#[derive(Default)]
#[must_use]
pub(super) struct Attached(Option<Taken>);

struct Taken {
    root: Inside,
    ids: Vec<String>,
    paths: Vec<String>,
}

impl Attached {
    /// The words with a line for each file.
    pub fn below(&self, words: &str) -> String {
        let paths = self.0.iter().flat_map(|taken| &taken.paths);
        let line = SAID.at("line").words();
        let lines: Vec<_> = paths.map(|path| line.replace("{path}", path)).collect();
        match (words, lines.is_empty()) {
            (_, true) => words.to_owned(),
            ("", _) => lines.join("\n"),
            _ => format!("{words}\n\n{}", lines.join("\n")),
        }
    }

    /// The message is on its way with them.
    pub fn sent(mut self) {
        if let Some(taken) = self.0.take() {
            waiting::sent(&taken.root, &taken.ids);
        }
    }
}

impl Drop for Attached {
    fn drop(&mut self) {
        if let Some(taken) = self.0.take() {
            waiting::give_back(&taken.root, &taken.paths);
        }
    }
}

/// A file that passed, perhaps without the programs that were in it.
pub(super) struct Checked(Option<(Vec<u8>, String)>);

impl Checked {
    pub fn bytes<'a>(&'a self, whole: &'a [u8]) -> &'a [u8] {
        self.0.as_ref().map_or(whole, |(anew, _)| anew)
    }

    /// Notes what was left out.
    pub fn says(self, done: &mut Map<String, Value>) {
        if let Some((_, words)) = self.0 {
            done.insert("note".to_owned(), words.into());
        }
    }
}

fn not_kept(account: &str, request: &str, wrong: &crate::workspace::Wrong) {
    Event::new(
        Level::Warning,
        "web.file.not_kept",
        "An uploaded file could not be kept",
    )
    .request(request)
    .code("account", account)
    .error(format_args!("{wrong:?}"))
    .outcome(Outcome::Failed)
    .write();
}

pub(super) fn unchecked(request: &str, error: &std::io::Error) {
    let words = "Nobody could tell what a file is, so it was not taken";
    Event::new(Level::Warning, "web.file.not_checked", words)
        .request(request)
        .error(format_args!("{:?}", error.kind()))
        .outcome(Outcome::Failed)
        .write();
}
