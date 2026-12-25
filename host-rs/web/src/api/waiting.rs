//! What a page asks of the messages that wait in a chat, and of the words added to its request.

use std::sync::Arc;

use http::StatusCode;
use jarvis_contracts::{Json, LIMITS, TEXTS, is_effort};
use serde_json::{Value, json};
use tokio::runtime::Handle;

use super::{
    Answer, Api, Asked, Said, is_id,
    send::{MESSAGE, RUN, SENT, bad, id_or_none, named, typed, wish, wordless, zone},
};
use crate::{
    runs::{Kind, Manner, Place, Queued, Run, are_there, is_compact, new_id},
    store::access::Identity,
};

const QUEUE: Json = TEXTS.at("queue");
const WAITING: Json = LIMITS.at("queue");
/// The largest place that a page may name. A larger one is a mistake.
const LAST_PLACE: u64 = 1000;

fn full() -> Said {
    let most = |of: &str| WAITING.at(of).whole().to_string();
    let words = QUEUE.at("full").words();
    let words = words.replace("{chat}", &most("chat"));
    let words = words.replace("{account}", &most("account"));
    Said::error(StatusCode::TOO_MANY_REQUESTS, &words)
}

fn invalid() -> Said {
    bad(MESSAGE.at("invalid").words())
}

fn gone() -> Said {
    Said::error(StatusCode::NOT_FOUND, QUEUE.at("gone").words())
}

fn no_run() -> Said {
    Said::error(StatusCode::CONFLICT, RUN.at("none").words())
}

fn fine(said: &Value) -> Said {
    Said::json(StatusCode::OK, said)
}

/// The chat and the entry that a page names.
fn entry<'a>(asked: &'a Asked<'_>) -> Option<(&'a str, &'a str)> {
    let id = |name| asked.words(name).filter(|id| is_id(id));
    Some((id("chat")?, id("id")?))
}

fn started(run: &Run) -> Value {
    json!({"chat": run.chat, "request": run.request})
}

impl Api {
    /// The words as an entry that is sent the way the page asks.
    fn queued(&self, asked: &Asked<'_>, user: &Identity, words: &str) -> anyhow::Result<Queued> {
        let flag = |name| asked.body.get(name) == Some(&Value::Bool(true));
        let effort = asked.words("effort").filter(|effort| is_effort(effort));
        Ok(Queued {
            speak: flag("speak"),
            opus: flag("speak") && asked.words("audio") == Some("opus"),
            effort: effort.unwrap_or_default().to_owned(),
            timezone: zone(asked.body.get("timezone")),
            web_owner: user.owner,
            session: asked.session(),
            ..Queued::new(words.to_owned())?
        })
    }

    /// The chat's queue, which each page that follows its request gets, too.
    fn tell_queue(&self, profile: &str, chat: &str) -> Value {
        let view = self.life.queues.view(profile, chat);
        if let Some(run) = self.life.run_of(profile, Some(chat)) {
            run.tell("queue", view.clone());
        }
        view
    }

    /// What waits for a request and after it, once either changed.
    fn tell_all(&self, profile: &str, run: &Run) -> Value {
        let steers = run.tell_steers();
        json!({"queue": self.tell_queue(profile, &run.chat), "steers": steers})
    }

    /// `/api/steer`: adds words to the request that runs. Words that it cannot take wait first in its
    /// chat.
    pub(super) fn steer(&self, asked: &Asked<'_>, user: &Identity) -> Answer {
        let profile = &user.profile;
        self.access.did(profile, SENT);
        let Some((request, chat)) = named(asked) else {
            return Ok(invalid());
        };
        let Some(words) = typed(&asked.body) else {
            return Ok(bad(&wordless()));
        };
        let is_named = |run: &Arc<Run>| run.is_named(request, chat);
        let running = self.life.run_of(profile, None).filter(is_named);
        let attached = match self.attaches(&asked.body, profile)? {
            Ok(attached) => attached,
            Err(said) => return Ok(said),
        };
        let item = self.queued(asked, user, &attached.below(words))?;
        let is_identified = asked.body.get("identified") == Some(&Value::Bool(true));
        if let Some(run) = &running
            && self.has_workspaces()?
            && self.life.adds(run, &item)
        {
            attached.sent();
            let mut said = json!({"steered": true});
            if is_identified {
                run.tell_steers();
                said["id"] = item.id.into();
            }
            return Ok(fine(&said));
        }
        let chat = running.map_or_else(|| chat.to_owned(), |run| run.chat.clone());
        if chat.is_empty() {
            return Ok(fine(&json!({"steered": false})));
        }
        if self
            .life
            .queues
            .add(profile, &chat, item, Place::First)
            .is_err()
        {
            return Ok(full());
        }
        attached.sent();
        let view = self.tell_queue(profile, &chat);
        // The request may have ended meanwhile.
        Handle::current().block_on(self.life.start_next(profile, None));
        Ok(fine(
            &json!({"steered": false, "chat": chat, "queue": view}),
        ))
    }

    /// `/api/queue/add`: a message that waits in a chat, which is named by its ID or by its request, or
    /// in a new one. It goes last, or where the page took it from. One that interrupts goes first and
    /// stops the request.
    pub(super) fn queue_add(&self, asked: &Asked<'_>, user: &Identity) -> Answer {
        let (profile, body) = (&user.profile, &asked.body);
        self.access.did(profile, SENT);
        let kind = match body.get("kind").map(Value::as_str) {
            None | Some(Some("message")) => Kind::Message,
            Some(Some("compact")) => Kind::Compact,
            Some(_) => return Ok(invalid()),
        };
        let (words, images) = if body.contains_key("images") {
            if kind != Kind::Message {
                return Ok(invalid());
            }
            let wish = match wish(body, || self.sees_pictures())? {
                Ok(wish) => wish,
                Err(words) => return Ok(bad(&words)),
            };
            if !are_there(self.life.root(), profile, &wish.images) {
                return Ok(bad(MESSAGE.at("picture_gone").words()));
            }
            (wish.words, wish.images)
        } else {
            match typed(body) {
                Some(words) => (words.to_owned(), Vec::new()),
                None => return Ok(bad(&wordless())),
            }
        };
        let interrupts = body.get("interrupt") == Some(&Value::Bool(true));
        let (Some(chat), Some(request)) = (id_or_none(body, "chat"), id_or_none(body, "request"))
        else {
            return Ok(invalid());
        };
        if interrupts && kind == Kind::Message && request.is_empty() {
            return Ok(invalid());
        }
        let mut chat = chat.to_owned();
        if chat.is_empty() && !request.is_empty() {
            let run = self.life.run_of(profile, None);
            match run.filter(|run| run.request == request) {
                Some(run) => chat.clone_from(&run.chat),
                None => return Ok(no_run()),
            }
        }
        let at = match body.get("at") {
            None | Some(Value::Null) => None,
            Some(at) => match at.as_u64().filter(|at| *at <= LAST_PLACE) {
                Some(at) => usize::try_from(at).ok(),
                None => return Ok(invalid()),
            },
        };
        if kind == Kind::Compact && (chat.is_empty() || !is_compact(&words)) {
            return Ok(invalid());
        }
        if chat.is_empty() {
            chat = new_id()?; // its first message waits for a request elsewhere
        }
        let active = interrupts
            .then(|| self.life.run_of(profile, Some(&chat)))
            .flatten();
        if active
            .as_ref()
            .is_some_and(|run| !request.is_empty() && run.request != request)
        {
            return Ok(no_run());
        }
        let attached = match self.attaches(body, profile)? {
            Ok(_) if kind == Kind::Compact && body.contains_key("files") => return Ok(invalid()),
            Ok(attached) => attached,
            Err(said) => return Ok(said),
        };
        let item = Queued {
            kind,
            priority: interrupts,
            images,
            ..self.queued(asked, user, &attached.below(&words))?
        };
        let place = match at {
            _ if interrupts => Place::First,
            Some(at) => Place::At(at),
            None => Place::Last,
        };
        if self.life.queues.add(profile, &chat, item, place).is_err() {
            return Ok(full());
        }
        attached.sent();
        let mut view = self.tell_queue(profile, &chat);
        if let Some(run) = active {
            let how = Manner {
                settles: kind == Kind::Message,
                replaces: true,
            };
            self.life.stop(profile, &run.request, "", how);
        }
        let prefer = interrupts.then_some(&*chat);
        let next = Handle::current().block_on(self.life.start_next(profile, prefer));
        if next.is_some() {
            view = self.life.queues.view(profile, &chat);
        }
        let mut said = json!({"chat": chat, "queue": view});
        if let Some(run) = next {
            said["run"] = started(&run);
        }
        Ok(fine(&said))
    }

    /// `/api/queue/edit`: changes the words of a message that waits, or of words that the request did
    /// not get yet.
    pub(super) fn queue_edit(&self, asked: &Asked<'_>, user: &Identity) -> Answer {
        let profile = &user.profile;
        let Some((chat, id)) = entry(asked) else {
            return Ok(invalid());
        };
        let Some(words) = typed(&asked.body) else {
            return Ok(bad(&wordless()));
        };
        if let Some(run) = self.life.run_of(profile, Some(chat))
            && run.inbox.edit(id, words)
        {
            self.life.queues.reword(profile, id, words);
            return Ok(fine(&self.tell_all(profile, &run)));
        }
        if !self.life.queues.edit(profile, chat, id, words) {
            return Ok(gone());
        }
        Ok(fine(&json!({"queue": self.tell_queue(profile, chat)})))
    }

    /// `/api/queue/remove`: takes a message out, and gives the page what it said.
    pub(super) fn queue_remove(&self, asked: &Asked<'_>, user: &Identity) -> Answer {
        let profile = &user.profile;
        let Some((chat, id)) = entry(asked) else {
            return Ok(invalid());
        };
        if let Some(run) = self.life.run_of(profile, Some(chat))
            && let Some(Ok(words)) = run.inbox.claim(id, |_| Ok::<_, ()>(()))
        {
            self.life.queues.let_go(profile, &[id.to_owned()]);
            let mut said = json!({"item": {"id": id, "text": words}});
            let mut all = self.tell_all(profile, &run);
            for name in ["queue", "steers"] {
                said[name] = all[name].take();
            }
            return Ok(fine(&said));
        }
        let Some(item) = self.life.queues.remove(profile, chat, id) else {
            return Ok(gone());
        };
        let mut shown = item.shown();
        if !item.images.is_empty() {
            shown["images"] = json!(item.images);
            shown["text"] = item.text.into(); // the words alone: the page has the pictures
        }
        let view = self.tell_queue(profile, chat);
        Ok(fine(&json!({"item": shown, "queue": view})))
    }

    /// `/api/queue/send`: sends a message now. The chat's request stops for it once its tools have
    /// ended.
    pub(super) fn queue_send(&self, asked: &Asked<'_>, user: &Identity) -> Answer {
        let (profile, session) = (&user.profile, asked.session());
        let Some((chat, id)) = entry(asked) else {
            return Ok(invalid());
        };
        let queues = &self.life.queues;
        if let Some(run) = self.life.run_of(profile, Some(chat)) {
            if !queues.prioritize(profile, chat, id, &session, user.owner) {
                let item = Queued {
                    id: id.to_owned(),
                    priority: true,
                    session: run.session.clone(),
                    ..self.queued(asked, user, "")?
                };
                let moved = run.inbox.claim(id, |words| {
                    let text = words.to_owned();
                    queues.add(profile, chat, Queued { text, ..item }, Place::First)
                });
                match moved {
                    None => return Ok(gone()),
                    Some(Err(_)) => return Ok(full()),
                    Some(Ok(_)) => queues.let_go(profile, &[id.to_owned()]),
                }
            }
            let all = self.tell_all(profile, &run);
            let how = Manner {
                settles: true,
                replaces: true,
            };
            let interrupted = self.life.stop(profile, &run.request, chat, how);
            if !interrupted {
                Handle::current().block_on(self.life.start_next(profile, Some(chat)));
            }
            let mut said = json!({"interrupted": interrupted});
            for name in ["queue", "steers"] {
                said[name] = all[name].clone();
            }
            return Ok(fine(&said));
        }
        let Some(item) = queues.take(profile, chat, id) else {
            return Ok(gone());
        };
        let elsewhere = |run: Option<Arc<Run>>| {
            let mut said = json!({"error": RUN.at("elsewhere").words()});
            if let Some(run) = run {
                said["busy_chat"] = run.chat.clone().into();
            }
            Ok(Said::json(StatusCode::CONFLICT, &said))
        };
        let other = self.life.run_of(profile, None);
        if other.is_some() || self.life.line.holds(profile) {
            self.life.put_back(profile, chat, item);
            return elsewhere(other);
        }
        let item = item.selected(&session, user.owner);
        let run = self.life.start_queued(profile, chat.to_owned(), item);
        if let Some(run) = Handle::current().block_on(run) {
            let view = queues.view(profile, chat);
            return Ok(fine(&json!({"run": started(&run), "queue": view})));
        }
        if let Some(other) = self.life.run_of(profile, None) {
            return elsewhere(Some(other)); // another chat won the start
        }
        let view = self.tell_queue(profile, chat);
        let said = json!({"error": QUEUE.at("not_started").words(), "queue": view});
        Ok(Said::json(StatusCode::SERVICE_UNAVAILABLE, &said))
    }
}
