//! Sending a message, following its reply, stopping it, adding words to it and summing a chat up.

use std::sync::Arc;

use bytes::Bytes;
use http::StatusCode;
use jarvis_contracts::{Json, LIMITS, TEXTS, is_effort};
use jarvis_program::pyjson;
use serde_json::{Map, Value, json};
use tokio::{
    runtime::Handle,
    sync::{OwnedSemaphorePermit, mpsc},
    task::spawn_blocking,
};

use super::{
    Answer, Api, Asked, Content, Pieces, Said, is_id,
    places::{Kind, Place},
};
use crate::{
    runs::{Manner, NotStarted, Page, Refused, Send, known_zone, new_id},
    store::access::Identity,
    told,
    words::strip,
};

const EVENTS: &str = "application/x-ndjson; charset=utf-8";
pub(super) const RUN: Json = TEXTS.at("run");
pub(super) const MESSAGE: Json = TEXTS.at("message");
const COMPACTION: Json = TEXTS.at("compaction");
const LONGEST: usize = LIMITS.at("message").at("characters").whole();
const MOST_PICTURES: usize = LIMITS.at("picture").at("per_message").whole();
/// A page's place among its account's, and among all.
type PagePlace = (Place, OwnedSemaphorePermit);
/// What an account's list of people says it did last.
pub(super) const SENT: &str = "Sent a message";

/// A whole number with a comma after each thousand.
fn grouped(number: usize) -> String {
    let digits = number.to_string();
    let mut words = String::new();
    for (at, digit) in digits.chars().enumerate() {
        if at > 0 && (digits.len() - at).is_multiple_of(3) {
            words.push(',');
        }
        words.push(digit);
    }
    words
}

pub(super) fn bad(words: &str) -> Said {
    Said::error(StatusCode::BAD_REQUEST, words)
}

/// What is said to words that are none, or too many.
pub(super) fn wordless() -> String {
    let words = MESSAGE.at("words").words();
    words.replace("{most}", &grouped(LONGEST))
}

/// Whether files go with a message, which says enough then.
fn has_files(body: &Map<String, Value>) -> bool {
    let files = body.get("files").and_then(Value::as_array);
    files.is_some_and(|files| !files.is_empty())
}

/// What someone typed, without the space around it.
pub(super) fn typed(body: &Map<String, Value>) -> Option<&str> {
    let words = body.get("message")?.as_str()?;
    let has_words = !strip(words).is_empty() || has_files(body);
    let is_fine = has_words && words.chars().count() <= LONGEST;
    is_fine.then(|| strip(words))
}

/// An ID that may be left out: "" then, and `None` when it is something else.
pub(super) fn id_or_none<'a>(body: &'a Map<String, Value>, name: &str) -> Option<&'a str> {
    match body.get(name) {
        None | Some(Value::Null) => Some(""),
        Some(id) => id.as_str().filter(|id| is_id(id)),
    }
}

/// How a message is answered, as its page asks for it.
pub(super) struct Wish {
    chat: String,
    pub words: String,
    clip: String,
    pub images: Vec<String>,
    speak: bool,
    opus: bool,
    effort: String,
    /// Where the user is, or "" for where this computer is.
    timezone: String,
}

/// Reads a message, or says what is wrong with it. `sees` says whether the model takes pictures.
pub(super) fn wish(
    body: &Map<String, Value>,
    sees: impl FnOnce() -> anyhow::Result<bool>,
) -> anyhow::Result<Result<Wish, String>> {
    let wrong = |words: Json| Ok(Err(words.words().to_owned()));
    let images: Vec<String> = match body.get("images") {
        None | Some(Value::Null) => Vec::new(),
        Some(Value::Array(images)) if images.len() <= MOST_PICTURES => {
            let ids = images.iter().map(|id| id.as_str().filter(|id| is_id(id)));
            match ids.map(|id| id.map(str::to_owned)).collect() {
                Some(ids) => ids,
                None => return wrong(MESSAGE.at("picture")),
            }
        }
        Some(_) => {
            let words = MESSAGE.at("pictures").words();
            return Ok(Err(words.replace("{most}", &MOST_PICTURES.to_string())));
        }
    };
    if !images.is_empty() && !sees()? {
        return wrong(MESSAGE.at("no_pictures"));
    }
    let words = body.get("message").and_then(Value::as_str);
    let has_more = !images.is_empty() || has_files(body);
    let words = words
        .filter(|words| words.chars().count() <= LONGEST && (has_more || !strip(words).is_empty()));
    let Some(words) = words else {
        return Ok(Err(wordless()));
    };
    let speak = body.get("speak").map_or(Some(false), Value::as_bool);
    let effort = body.get("effort").map_or(Some(""), Value::as_str);
    let effort = effort.filter(|effort| effort.is_empty() || is_effort(effort));
    let is_opus = match body.get("audio").map(Value::as_str) {
        None | Some(Some("wav")) => Some(false),
        Some(Some("opus")) => Some(true),
        Some(_) => None,
    };
    let (Some(speak), Some(effort), Some(opus)) = (speak, effort, is_opus) else {
        return wrong(MESSAGE.at("options"));
    };
    let (Some(chat), Some(clip)) = (id_or_none(body, "chat"), id_or_none(body, "clip")) else {
        return wrong(MESSAGE.at("chat"));
    };
    Ok(Ok(Wish {
        chat: chat.to_owned(),
        words: strip(words).to_owned(),
        clip: clip.to_owned(),
        images,
        speak,
        opus,
        effort: effort.to_owned(),
        timezone: zone(body.get("timezone")),
    }))
}

/// The time zone that a page names, or "" for one that is in no zone database.
pub(super) fn zone(named: Option<&Value>) -> String {
    let named = named.and_then(Value::as_str).unwrap_or_default();
    known_zone(named).to_owned()
}

/// One event as a page gets it.
fn event(kind: &str, values: Value) -> Bytes {
    let mut event = Map::new();
    event.insert("type".to_owned(), kind.into());
    if let Value::Object(values) = values {
        event.extend(values.into_iter().filter(|(name, _)| name != "type"));
    }
    (pyjson::dumps_letters(&event.into()) + "\n").into()
}

fn events(taken: mpsc::Receiver<Bytes>) -> Said {
    Said {
        status: StatusCode::OK,
        kind: EVENTS.to_owned(),
        body: Content::Pieces(
            Pieces {
                size: None,
                taken,
                until: None,
            }
            .into(),
        ),
        extra: Vec::new(),
        sign_in: None,
    }
}

/// An answer that is one event and its end.
fn only(event: Bytes) -> Said {
    let pieces = [event, Bytes::new()];
    let (out, taken) = mpsc::channel(pieces.len());
    for piece in pieces {
        let _ = out.try_send(piece); // there is room for both
    }
    events(taken)
}

impl Api {
    /// `/api/send`: starts the reply to a message, and sends the page its events.
    pub(super) fn send(&self, asked: &Asked<'_>, user: &Identity) -> Answer {
        let Some(request) = asked.words("request").filter(|request| is_id(request)) else {
            return Ok(bad(MESSAGE.at("invalid").words()));
        };
        self.access.did(&user.profile, SENT);
        let wish = match wish(&asked.body, || self.sees_pictures())? {
            Ok(wish) => wish,
            Err(words) => return Ok(bad(&words)),
        };
        let refused = |why| told::refused(request, Some(&user.profile), "message", why);
        let failed = |words: Json| only(event("error", json!({"error": words.words()})));
        let limit = self.usage.refusal(&user.profile, || Ok(user.owner))?;
        if let Some(words) = limit {
            refused("usage-limit");
            let said = json!({"error": words, "limit": true});
            return Ok(only(event("error", said)));
        }
        let Some(place) = self.place(&user.profile) else {
            refused("busy");
            return Ok(failed(RUN.at("busy")));
        };
        let attached = match self.attaches(&asked.body, &user.profile)? {
            Ok(attached) => attached,
            Err(said) => return Ok(only(event("error", json!({"error": said.words()})))),
        };
        let is_known = !wish.chat.is_empty();
        let chat = if is_known { wish.chat } else { new_id()? };
        let started = Handle::current().block_on(self.life.start(Send {
            profile: user.profile.clone(),
            session: asked.session(),
            request: request.to_owned(),
            chat,
            is_known,
            words: attached.below(&wish.words),
            clip: wish.clip,
            images: wish.images,
            speak: wish.speak,
            opus: wish.opus,
            effort: wish.effort,
            timezone: wish.timezone,
            web_owner: user.owner,
            queued: None,
        }));
        Ok(match started {
            Ok((_, page)) => {
                attached.sent();
                let is_told = asked.body.get("announce") == Some(&Value::Bool(true));
                self.follows(asked, user, page, is_told, place)
            }
            Err(NotStarted::Refused(Refused::Elsewhere(chat))) => {
                refused("busy-in-another-chat");
                let said = json!({"error": RUN.at("elsewhere").words(), "busy_chat": chat});
                only(event("error", said))
            }
            Err(NotStarted::Refused(Refused::Busy)) => {
                refused("busy");
                failed(RUN.at("busy"))
            }
            Err(NotStarted::Refused(Refused::Draining)) => {
                refused("restarting");
                failed(RUN.at("restarting"))
            }
            // The stop came first, over a slow line: nothing runs.
            Err(NotStarted::Refused(Refused::Stopped)) => only(event("stopped", json!({}))),
            Err(NotStarted::Failed(error)) => {
                told::not_started(request, &user.profile, &error);
                failed(RUN.at("unsaved"))
            }
        })
    }

    /// Room for one more page of an account that follows a request.
    fn place(&self, profile: &str) -> Option<PagePlace> {
        let own = self.places.take(profile, Kind::Page)?;
        Some((own, Arc::clone(&self.pages).try_acquire_owned().ok()?))
    }

    /// Sends a page the events of a request until that is over, or the page's session ends. The
    /// request goes on without the page.
    fn follows(
        &self,
        asked: &Asked<'_>,
        user: &Identity,
        page: Page,
        is_told: bool,
        place: PagePlace,
    ) -> Said {
        let who: Arc<(String, String)> = Arc::new((asked.session(), user.profile.clone()));
        let access = Arc::clone(&self.access);
        // Whether the session is still the account's own.
        let may_follow = move || {
            let (access, who) = (Arc::clone(&access), Arc::clone(&who));
            async move {
                let user = spawn_blocking(move || access.session(&who.0).map(|user| (user, who)));
                let (user, who) = user.await.ok()?.ok()?;
                Some(user.is_some_and(|user| user.profile == who.1))
            }
        };
        events(page.stream(is_told, may_follow, place))
    }

    /// `/api/run/follow`: the events of a chat's request, from the one after `after`.
    pub(super) fn follow_run(&self, asked: &Asked<'_>, user: &Identity) -> Answer {
        let refused = || Ok(bad(MESSAGE.at("invalid").words()));
        let Some(chat) = asked.words("chat").filter(|chat| is_id(chat)) else {
            return refused();
        };
        let request = match asked.body.get("request") {
            None => None,
            Some(request) => match request.as_str().filter(|request| is_id(request)) {
                Some(request) => Some(request),
                None => return refused(),
            },
        };
        let after = match asked.body.get("after") {
            None => 0,
            Some(after) => match after.as_u64() {
                Some(after) => after,
                None => return refused(),
            },
        };
        let Some(place) = self.place(&user.profile) else {
            return Ok(Said::error(
                StatusCode::SERVICE_UNAVAILABLE,
                RUN.at("busy").words(),
            ));
        };
        let profile = &user.profile;
        let over = || -> anyhow::Result<Option<Said>> {
            let Some(request) = request else {
                return Ok(None);
            };
            let kept = self
                .chats
                .of(profile)
                .committed(chat, request, &self.shown)?;
            Ok(kept.map(|kept| only(event(kept["type"].as_str().unwrap_or("done"), kept.clone()))))
        };
        if self.life.run_of(profile, Some(chat)).is_none()
            && let Some(said) = over()?
        {
            return Ok(said);
        }
        let run = Handle::current().block_on(self.life.expected(profile, chat));
        // That may have taken a while.
        if !self.is_still(asked, user)? {
            return Ok(Said::error(StatusCode::UNAUTHORIZED, super::SIGN_IN_FIRST));
        }
        if let Some(run) = run.filter(|run| request.is_none_or(|request| run.request == request)) {
            let page = run.feed.follow(after);
            return Ok(self.follows(asked, user, page, true, place));
        }
        if let Some(said) = over()? {
            return Ok(said);
        }
        // The page asks again, and then hears the request go on.
        if self.life.is_stopping() {
            let words = RUN.at("restarting").words();
            return Ok(Said::error(StatusCode::SERVICE_UNAVAILABLE, words));
        }
        Ok(only(event(
            "error",
            json!({"error": RUN.at("none").words()}),
        )))
    }

    /// Whether the model takes pictures now.
    pub(super) fn sees_pictures(&self) -> anyhow::Result<bool> {
        let can = self.ask(crate::link::Question::Abilities {
            profile: None,
            opens: false,
        })?;
        Ok(can["vision"] == true)
    }

    /// `/api/stop`: names the request, or its chat from a page that did not send it.
    pub(super) fn stop_run(&self, asked: &Asked<'_>, user: &Identity) -> Answer {
        let Some((request, chat)) = named(asked) else {
            return Ok(bad(MESSAGE.at("invalid").words()));
        };
        let how = Manner::default();
        let stopped = self.life.stop(&user.profile, request, chat, how);
        Ok(Said::json(StatusCode::OK, &json!({"stopped": stopped})))
    }

    /// `/api/tasks/stop`: ends a command that goes on beside a chat.
    pub(super) fn stop_task(&self, asked: &Asked<'_>, user: &Identity) -> Answer {
        let chat = asked.words("chat").filter(|chat| is_id(chat));
        let (Some(chat), Some(id)) = (chat, asked.words("id")) else {
            return Ok(bad(MESSAGE.at("invalid").words()));
        };
        let stopped = self.life.stop_task(&user.profile, chat, id);
        Ok(Said::json(StatusCode::OK, &json!({"stopped": stopped})))
    }

    /// `/api/chats/compact`: sums a chat up, and answers once that is done.
    pub(super) fn compact_chat(&self, asked: &Asked<'_>, user: &Identity) -> Answer {
        let profile = &user.profile;
        if let Some(words) = self.usage.refusal(profile, || Ok(user.owner))? {
            let said = json!({"error": words, "limit": true});
            return Ok(Said::json(StatusCode::TOO_MANY_REQUESTS, &said));
        }
        self.access.did(profile, "Compacted a chat");
        let Some(chat) = asked.words("chat").filter(|chat| is_id(chat)) else {
            return Ok(bad(TEXTS.at("chats").at("invalid").words()));
        };
        let (session, focus) = (asked.session(), asked.words("focus").unwrap_or_default());
        let done = self.life.compact(profile, &session, chat, focus);
        let done = Handle::current().block_on(done)?;
        let no = |status, why| Said::error(status, COMPACTION.at(why).words());
        Ok(match done {
            Ok((status, body)) => {
                let status = StatusCode::from_u16(status).map_err(anyhow::Error::from);
                Said::json(status?, &body)
            }
            Err(Refused::Draining) => no(StatusCode::SERVICE_UNAVAILABLE, "restarting"),
            Err(Refused::Stopped) => no(StatusCode::CONFLICT, "cancelled"),
            Err(Refused::Busy | Refused::Elsewhere(_)) => no(StatusCode::CONFLICT, "busy"),
        })
    }
}

/// The request and the chat that a page names, "" for one that it does not. It names one of them.
pub(super) fn named<'a>(asked: &'a Asked<'_>) -> Option<(&'a str, &'a str)> {
    let named = (
        id_or_none(&asked.body, "request")?,
        id_or_none(&asked.body, "chat")?,
    );
    (named != ("", "")).then_some(named)
}

#[cfg(test)]
mod tests {
    use super::*;

    fn said(body: Value) -> String {
        let Value::Object(body) = body else {
            panic!("not an object")
        };
        match wish(&body, || Ok(false)).unwrap() {
            Ok(wish) => format!(
                "{}|{}|{}|{}",
                wish.words, wish.speak, wish.opus, wish.effort
            ),
            Err(words) => words,
        }
    }

    #[test]
    fn a_message_is_read_as_the_page_sends_it() {
        assert_eq!(said(json!({"message": " Rain? "})), "Rain?|false|false|");
        let all = json!({
            "message": "Rain?", "speak": true, "audio": "opus", "effort": "low", "images": [],
            "chat": null, "clip": null,
        });
        assert_eq!(said(all), "Rain?|true|true|low");
    }

    #[test]
    fn only_a_place_of_the_zone_database_is_taken_from_a_page() {
        for (named, taken) in [
            (json!("Europe/Paris"), "Europe/Paris"),
            (json!("UTC"), "UTC"),
            (json!("Mars/Olympus"), ""),
            (json!("../../etc/passwd"), ""),
            (json!("/etc/localtime"), ""),
            (json!("Europe/Paris\nTZ=x"), ""),
            (json!("x".repeat(65)), ""),
            (json!(7), ""),
        ] {
            assert_eq!(zone(Some(&named)), taken, "{named}");
        }
        assert_eq!(zone(None), ""); // an older page
    }

    #[test]
    fn what_is_wrong_with_a_message_is_said() {
        let id = "a".repeat(32);
        for (body, words) in [
            (json!({}), "Enter a message of up to 10,000 characters."),
            (
                json!({"message": " \n"}),
                "Enter a message of up to 10,000 characters.",
            ),
            (
                json!({"message": "x".repeat(10_001)}),
                "Enter a message of up to 10,000 characters.",
            ),
            (
                json!({"message": "x", "speak": 1}),
                "Invalid speech or effort option.",
            ),
            (
                json!({"message": "x", "audio": "mp3"}),
                "Invalid speech or effort option.",
            ),
            (
                json!({"message": "x", "effort": "no"}),
                "Invalid speech or effort option.",
            ),
            (
                json!({"message": "x", "chat": "no"}),
                "Invalid chat or recording.",
            ),
            (
                json!({"message": "x", "clip": 1}),
                "Invalid chat or recording.",
            ),
            (
                json!({"message": "x", "images": "no"}),
                "Attach up to 4 valid images.",
            ),
            (
                json!({"message": "x", "images": [1]}),
                "Invalid image attachment.",
            ),
            (
                json!({"message": "x", "images": vec![id.clone(); 5]}),
                "Attach up to 4 valid images.",
            ),
            (
                json!({"message": "x", "images": vec![id]}),
                "Image attachments are unavailable here.",
            ),
        ] {
            assert_eq!(said(body.clone()), words, "{body}");
        }
    }
}
