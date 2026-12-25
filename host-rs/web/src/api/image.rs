//! A picture that is to go with a message: `/api/image`.
//!
//! Whether an account may send one now is decided before its body is read.

use std::{
    collections::{HashMap, HashSet, VecDeque},
    sync::{Arc, Mutex, MutexGuard, PoisonError},
    time::{Duration, Instant},
};

use bytes::Bytes;
use http::StatusCode;
use jarvis_contracts::{CHOICES, Json, TEXTS};
use jarvis_pictures::PICTURE;
use jarvis_program::log::{Event, Level, Outcome};
use serde_json::{Map, json};
use tokio::task::spawn_blocking;

use super::{Api, Asked, Halt, Said, Turned, room::Place};
use crate::{
    door::{Call, Wanted},
    link::Question,
    runs,
    store::usage::Way,
    workspace::looked::{self, NOT_CHECKED},
};

pub const PATH: &str = "/api/image";
pub const LARGEST: usize = PICTURE.at("bytes").whole();
const KINDS: [&str; 5] = CHOICES.at("picture_type").names();
pub const DECODED_AT_ONCE: usize = PICTURE.at("decoded_at_once").whole();
/// How many an account may send within how long.
const MOST: usize = PICTURE.at("uploads").whole();
const WITHIN: Duration = Duration::from_secs(PICTURE.at("uploads_seconds").whole() as u64);
const SAID: Json = TEXTS.at("picture");

fn no(status: StatusCode, name: &str) -> Said {
    Said::error(status, SAID.at(name).words())
}

/// What is said to a picture that takes too long to come, or comes in part.
pub fn not_whole(is_slow: bool) -> Said {
    match is_slow {
        true => no(StatusCode::REQUEST_TIMEOUT, "slow"),
        false => no(StatusCode::BAD_REQUEST, "kinds"),
    }
}

/// Who sends files now, and who did lately.
pub struct Uploads {
    lately: Mutex<Lately>,
    /// How many an account may send within a while.
    most: usize,
}

impl Default for Uploads {
    fn default() -> Self {
        Self::new(MOST)
    }
}

#[derive(Default)]
struct Lately {
    under_way: HashSet<String>,
    began: HashMap<String, VecDeque<Instant>>,
}

/// The one upload of an account, until this is dropped.
pub struct Upload {
    all: Arc<Uploads>,
    account: String,
}

impl Uploads {
    pub fn new(most: usize) -> Self {
        Self {
            lately: Mutex::default(),
            most,
        }
    }

    fn lately(&self) -> MutexGuard<'_, Lately> {
        self.lately.lock().unwrap_or_else(PoisonError::into_inner)
    }

    /// Lets an account send one more, or names why not.
    pub fn admit(self: &Arc<Self>, account: &str, now: Instant) -> Result<Upload, &'static str> {
        let mut lately = self.lately();
        if lately.under_way.contains(account) {
            return Err("busy");
        }
        let is_over = |began: &Instant| now.duration_since(*began) >= WITHIN;
        lately.began.retain(|_, began| {
            while began.front().is_some_and(is_over) {
                began.pop_front();
            }
            !began.is_empty()
        });
        let began = lately.began.entry(account.to_owned()).or_default();
        if began.len() >= self.most {
            return Err("often");
        }
        began.push_back(now);
        lately.under_way.insert(account.to_owned());
        Ok(Upload {
            all: Arc::clone(self),
            account: account.to_owned(),
        })
    }
}

impl Drop for Upload {
    fn drop(&mut self) {
        self.all.lately().under_way.remove(&self.account);
    }
}

impl Api {
    /// A place for a picture of `length` bytes, or what its sender is told instead.
    pub(super) fn takes_picture(
        self: &Arc<Self>,
        wanted: &Wanted,
        length: usize,
    ) -> Result<Place, Turned> {
        let call = wanted.call.as_deref().ok_or_else(Halt::misplaced)?;
        let account = match self.may_send(wanted, call)? {
            Ok(account) => account,
            Err((said, account)) => return Err(Turned::Said(said.into(), account)),
        };
        let turned = |status, name| Turned::Said(no(status, name).into(), account.clone());
        let can = self.ask(Question::Abilities {
            profile: None,
            opens: false,
        })?;
        if can["vision"] != true {
            return Err(turned(StatusCode::NOT_FOUND, "unavailable"));
        }
        let upload = self
            .uploads
            .admit(&account, Instant::now())
            .map_err(|why| turned(StatusCode::TOO_MANY_REQUESTS, why))?;
        if !KINDS.contains(&call.kind.as_str()) || !(1..=LARGEST).contains(&length) {
            return Err(turned(StatusCode::BAD_REQUEST, "kinds"));
        }
        let is_owner = self.access.is_owner(&account)?;
        let place = self.room.files.enter(account.clone(), is_owner);
        let place = place.ok_or(Turned::NoRoom(account))?;
        Ok(place.with(upload))
    }

    /// The account that asks, or the answer to someone who may not use the site now.
    pub(super) fn may_send(
        &self,
        wanted: &Wanted,
        call: &Call,
    ) -> anyhow::Result<Result<String, (Said, String)>> {
        let account = std::cell::OnceCell::new();
        let asked = Asked {
            wanted,
            call,
            body: Map::new(),
            request: "",
            account: &account,
        };
        let refused = match self.member(&asked)? {
            Ok(user) => return Ok(Ok(user.profile)),
            Err(refused) => refused,
        };
        Ok(Err((refused, account.into_inner().unwrap_or_default())))
    }

    /// Checks a picture that came whole, and keeps it until its message is sent.
    pub(super) async fn picture(
        self: &Arc<Self>,
        wanted: &Wanted,
        body: Bytes,
        request: &str,
    ) -> (Result<Said, Halt>, String) {
        let Ok(turn) = Arc::clone(&self.decoding).acquire_owned().await else {
            return (Err(Halt::misplaced()), String::new());
        };
        let (api, wanted, request) = (Arc::clone(self), wanted.clone(), request.to_owned());
        let done = spawn_blocking(move || {
            let _turn = turn;
            let Some(call) = wanted.call.as_deref() else {
                return (Err(Halt::misplaced()), String::new());
            };
            // Whoever signed out while it came may keep nothing here.
            let account = match api.may_send(&wanted, call) {
                Ok(Ok(account)) => account,
                Ok(Err((said, account))) => return (Ok(said), account),
                Err(error) => return (Err(error.into()), String::new()),
            };
            (api.keep_picture(&account, &body, &request), account)
        });
        done.await.unwrap_or_else(|_| {
            let panicked = Halt(anyhow::anyhow!("it panicked"));
            (Err(panicked), String::new())
        })
    }

    fn keep_picture(&self, account: &str, body: &[u8], request: &str) -> Result<Said, Halt> {
        if let Some(refused) = self.meter_of("web", account, Way::Up, body.len() as i64, true)? {
            return Ok(refused);
        }
        let picture = match looked::picture(body) {
            Ok(Ok(picture)) => picture,
            Ok(Err(why)) => return Ok(Said::error(StatusCode::UNPROCESSABLE_ENTITY, &why)),
            Err(error) => {
                super::upload::unchecked(request, &error);
                return Ok(super::files::no(NOT_CHECKED));
            }
        };
        Ok(match runs::keep(self.life.root(), account, &picture) {
            Ok(Some(id)) => Said::json(
                StatusCode::OK,
                &json!({
                    "image": id,
                    "width": picture.width,
                    "height": picture.height,
                    "mime": picture.mime,
                }),
            ),
            Ok(None) => no(StatusCode::UNPROCESSABLE_ENTITY, "no_room"),
            Err(error) => {
                let kind = error.downcast_ref().map(std::io::Error::kind);
                let words = "A picture could not be kept";
                Event::new(Level::Warning, "web.picture.not_kept", words)
                    .request(request)
                    .code("account", account)
                    .error(format_args!(
                        "{:?}",
                        kind.unwrap_or(std::io::ErrorKind::Other)
                    ))
                    .outcome(Outcome::Failed)
                    .write();
                no(StatusCode::INTERNAL_SERVER_ERROR, "not_kept")
            }
        })
    }
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn an_account_sends_one_at_a_time_and_so_many_in_a_while() {
        let uploads = Arc::new(Uploads::default());
        let now = Instant::now();
        let first = uploads.admit("a", now);
        assert_eq!(uploads.admit("a", now).err(), Some("busy"));
        assert!(uploads.admit("b", now).is_ok());
        drop(first);
        for _ in 1..MOST {
            assert!(uploads.admit("a", now).is_ok());
        }
        assert_eq!(uploads.admit("a", now).err(), Some("often"));
        let later = now + WITHIN;
        assert_eq!(
            uploads.admit("a", later - Duration::from_millis(1)).err(),
            Some("often")
        );
        assert!(uploads.admit("a", later).is_ok());
        assert_eq!(uploads.lately().began.len(), 1); // of `b` nothing is left
    }
}
