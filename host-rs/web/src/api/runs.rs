//! What a page asks of the request that runs in a chat: `webchat/run_control.py` in Rust, as far as
//! this program answers it.

use std::sync::Arc;

use bytes::Bytes;
use http::StatusCode;
use serde_json::Value;
use tokio::{runtime::Handle, sync::mpsc, task::spawn_blocking};

use super::{Answer, Api, Asked, Content, Halt, Said, chats::is_id};
use crate::{runs::Found, store::access::Identity};

const EVENTS: &str = "application/x-ndjson; charset=utf-8";
/// Events on their way to a page, beside those that wait for it: whoever signed out gets no more.
const AT_ONCE: usize = 1;

impl Api {
    /// `/api/run/follow`: the events of a chat's request, from the one after `after`.
    pub(super) fn follow_run(&self, asked: &Asked<'_>, user: &Identity) -> Answer {
        let refused = || Ok(Said::error(StatusCode::BAD_REQUEST, "Invalid request."));
        let Some(chat) = asked.words("chat").filter(|chat| is_id(chat)) else {
            return refused();
        };
        let request = asked.body.get("request");
        if request.is_some_and(|request| !request.as_str().is_some_and(is_id)) {
            return refused();
        }
        let request = request.and_then(Value::as_str);
        let after = match asked.body.get("after") {
            None => 0,
            Some(after) => match after.as_u64() {
                Some(after) => after,
                None => return refused(),
            },
        };
        let Ok(place) = Arc::clone(&self.pages).try_acquire_owned() else {
            return Err(Halt::HandOn); // the Python server says that it is full
        };
        let waits = Handle::current();
        let found = waits.block_on(self.runs.find(&self.link, &user.profile, chat, request))?;
        let (out, taken) = mpsc::channel(AT_ONCE);
        match found {
            Found::Over(event) => {
                waits.spawn(async move {
                    for piece in [event, Bytes::new()] {
                        let _ = out.send(piece).await; // the page may have left
                    }
                });
            }
            Found::Runs(feed) => {
                let who: Arc<(String, String)> = Arc::new((asked.session(), user.profile.clone()));
                let access = Arc::clone(&self.access);
                let page = feed.follow(after);
                // Whether the session is still the account's own.
                let may_follow = move || {
                    let (access, who) = (Arc::clone(&access), Arc::clone(&who));
                    async move {
                        let user =
                            spawn_blocking(move || access.session(&who.0).map(|user| (user, who)));
                        let (user, who) = user.await.ok()?.ok()?;
                        Some(user.is_some_and(|user| user.profile == who.1))
                    }
                };
                waits.spawn(async move {
                    let _place = place;
                    page.send(out, may_follow).await;
                });
            }
        }
        Ok(Said {
            status: StatusCode::OK,
            kind: EVENTS.to_owned(),
            body: Content::Pieces { size: None, taken },
            extra: Vec::new(),
            sign_in: None,
        })
    }
}
