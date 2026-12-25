//! The list of an account's chats, one chat as the page opens it, and what is changed of them.

use http::StatusCode;
use jarvis_contracts::{CHOICES, Json, LIMITS};
use jarvis_records::transcript::Transcript;
use serde_json::{Map, Value, json};
use tokio::runtime::Handle;

use super::{Answer, Api, Asked, Said};
use crate::{
    query::Query,
    store::{access::Identity, chats::MOST_CHATS},
    told,
    words::plain_line,
};

const TEXTS: Json = jarvis_contracts::TEXTS.at("chats");
const LONGEST_TITLE: usize = LIMITS.at("chat").at("title_characters").whole();
const PICTURES: [&str; 2] = CHOICES.at("reply_picture_type").list();
/// The most fields of a query that is read.
const MOST_FIELDS: usize = 4;

impl Api {
    pub(super) fn chats(&self, user: &Identity) -> Answer {
        Ok(Said::json(StatusCode::OK, &self.chats_of(user)?))
    }

    /// The account's chats, the latest first. Before them come those that are not kept yet: whose
    /// first request runs, and whose messages all wait.
    pub(super) fn chats_of(&self, user: &Identity) -> anyhow::Result<Value> {
        let profile = &user.profile;
        // In this order a reply that is saved meanwhile is in one of the two.
        let mut told = self.life.unsaved(profile);
        let kept = self.chats.of(profile).recent()?;
        let is_kept = |id: &Value| {
            kept.iter()
                .any(|(key, _)| Some(key.as_str()) == id.as_str())
        };
        let mut listed: Vec<Value> = Vec::new();
        for waiting in told["waiting"].as_array_mut().into_iter().flatten() {
            if !is_kept(&waiting["id"]) {
                listed.push(waiting.take());
            }
        }
        // A new chat whose first reply still runs: a reload must not lose it from the list.
        let running = told["running"].take();
        let is_listed = |chat: &Value| listed.iter().any(|listed| listed["id"] == chat["id"]);
        if running.is_object() && !is_kept(&running["id"]) && !is_listed(&running) {
            listed.insert(0, running);
        }
        listed.extend(kept.into_iter().map(|(_, chat)| chat));
        Ok(listed.into())
    }

    /// One chat, or the steps of one of its replies.
    pub(super) fn chat(&self, asked: &Asked<'_>, user: &Identity) -> Answer {
        let missing = || Said::error(StatusCode::NOT_FOUND, TEXTS.at("missing").words());
        let Some(query) = Query::read(&asked.call.query, MOST_FIELDS) else {
            return Ok(missing());
        };
        let Some(key) = query.only("chat") else {
            return Ok(missing());
        };
        if query.has("activity") {
            let request = query.only("activity").filter(|_| is_id(key));
            let Some(request) = request else {
                return Ok(missing());
            };
            let chats = self.chats.of(&user.profile);
            let steps = chats.activity(key, request, &self.shown)?;
            return Ok(Said::json(StatusCode::OK, &json!({"steps": steps})));
        }
        Ok(match self.chat_of(user, key, query.is("paged", "1"))? {
            Some(chat) => Said::json(StatusCode::OK, &chat),
            None => missing(),
        })
    }

    /// A chat as the page opens it: its messages and settings, its request and its queue.
    pub(super) fn chat_of(
        &self,
        user: &Identity,
        key: &str,
        paged: bool,
    ) -> anyhow::Result<Option<Value>> {
        if !is_id(key) {
            return Ok(None);
        }
        let profile = &user.profile;
        let read = || self.chats.of(profile).get(key, paged, &self.shown);
        let mut kept = read()?;
        // Opening a quiet chat gets it ready for its next request, which restores it, too.
        if let Some(session) = kept.as_ref().and_then(|kept| kept.cold.as_deref()) {
            let thawed = Transcript::of(&self.chats.profiles.join(profile), session);
            let _ = thawed.and_then(|transcript| transcript.thaw());
        }
        let going_on = self.life.going_on(profile, key);
        let mut told = Handle::current().block_on(going_on);
        let mut running = told["running"].take();
        let (steers, queue) = (told["steers"].take(), told["queue"].take());
        let (tasks, cut) = (told["tasks"].take(), told["cut_tasks"].take());
        let has = |list: &Value| list.as_array().is_some_and(|list| !list.is_empty());
        if kept.is_none() && running.is_null() && !has(&queue["items"]) {
            // Its request may have ended, and been kept, since the first look.
            kept = read()?;
            if kept.is_none() {
                return Ok(None);
            }
        }
        let mut chat = Map::new();
        let mut add = |name: &str, value: Value| {
            chat.insert(name.to_owned(), value);
        };
        add("id", key.into());
        if let Some(kept) = kept {
            add("title", kept.title.into());
            add("messages", kept.messages.into());
            if !kept.effort.is_empty() {
                add("effort", kept.effort.into());
            }
            if let Some(context) = kept.context {
                add("context", context);
            }
            if let Some(running) = running.as_object_mut() {
                running.shift_remove("chat");
                running.shift_remove("title");
            }
        } else {
            // The first request of a new chat is not kept until it ends.
            add(
                "title",
                running["title"].as_str().unwrap_or_default().into(),
            );
            add("messages", json!([]));
        }
        if running.is_object() {
            add("running", running);
            if has(&steers) {
                add("steers", steers);
            }
        }
        if has(&tasks) {
            add("tasks", tasks);
        }
        if has(&cut) {
            add("cut_tasks", cut);
        }
        add("queue", queue);
        Ok(Some(chat.into()))
    }

    /// The commands that go on beside a chat, and whether a request of it runs.
    pub(super) fn tasks(&self, asked: &Asked<'_>, user: &Identity) -> Answer {
        let query = Query::read(&asked.call.query, MOST_FIELDS);
        let key = query.as_ref().and_then(|query| query.only("chat"));
        let Some(key) = key.filter(|key| is_id(key)) else {
            let words = TEXTS.at("missing").words();
            return Ok(Said::error(StatusCode::NOT_FOUND, words));
        };
        let going_on = self.life.going_on(&user.profile, key);
        let told = Handle::current().block_on(going_on);
        let said = json!({
            "tasks": told["tasks"],
            "cut_tasks": told["cut_tasks"],
            "running": told["running"].is_object(),
        });
        Ok(Said::json(StatusCode::OK, &said))
    }

    pub(super) fn reply_image(&self, asked: &Asked<'_>, user: &Identity) -> Answer {
        let query = Query::read(&asked.call.query, MOST_FIELDS);
        let key = query.as_ref().and_then(|query| query.only("id"));
        let found = match key.filter(|key| is_id(key)) {
            Some(key) => self.chats.of(&user.profile).image(key)?,
            None => None,
        };
        Ok(
            match found.filter(|(kind, _)| PICTURES.contains(&kind.as_str())) {
                Some((kind, data)) => Said {
                    status: StatusCode::OK,
                    kind,
                    body: data.into(),
                    extra: Vec::new(),
                    sign_in: None,
                },
                None => Said::error(StatusCode::NOT_FOUND, TEXTS.at("no_image").words()),
            },
        )
    }

    pub(super) fn rename_chat(&self, asked: &Asked<'_>, user: &Identity) -> Answer {
        let Some(key) = asked.words("chat").filter(|key| is_id(key)) else {
            return Ok(Said::error(
                StatusCode::BAD_REQUEST,
                TEXTS.at("invalid").words(),
            ));
        };
        let Some(title) = asked.words("title").and_then(title) else {
            let words = TEXTS.at("title").words();
            let words = words.replace("{most}", &LONGEST_TITLE.to_string());
            return Ok(Said::error(StatusCode::BAD_REQUEST, &words));
        };
        Ok(match self.chats.of(&user.profile).rename(key, &title) {
            Ok(true) => Said::json(StatusCode::OK, &json!({"chat": key, "title": title})),
            Ok(false) => Said::error(StatusCode::NOT_FOUND, TEXTS.at("missing").words()),
            Err(_) => Said::error(
                StatusCode::INTERNAL_SERVER_ERROR,
                TEXTS.at("not_renamed").words(),
            ),
        })
    }

    /// Keeps the thinking effort that the next requests of a chat start at.
    pub(super) fn chat_effort(&self, asked: &Asked<'_>, user: &Identity) -> Answer {
        let key = asked.words("chat").filter(|key| is_id(key));
        let effort = asked.words("effort");
        let effort = effort.filter(|effort| jarvis_contracts::is_effort(effort));
        let (Some(key), Some(effort)) = (key, effort) else {
            return Ok(Said::error(
                StatusCode::BAD_REQUEST,
                TEXTS.at("effort").words(),
            ));
        };
        Ok(if self.chats.of(&user.profile).set_effort(key, effort)? {
            Said::json(StatusCode::OK, &json!({}))
        } else {
            Said::error(StatusCode::NOT_FOUND, TEXTS.at("missing").words())
        })
    }

    pub(super) fn delete_chat(&self, asked: &Asked<'_>, user: &Identity) -> Answer {
        let Some(key) = asked.words("chat").filter(|key| is_id(key)) else {
            return Ok(Said::error(
                StatusCode::BAD_REQUEST,
                TEXTS.at("invalid").words(),
            ));
        };
        let gone = match self.delete(user, &[key.to_owned()]) {
            Ok(gone) => gone,
            Err(error) => return Ok(kept(asked, user, &error, "kept")),
        };
        Ok(match gone {
            None => Said::error(StatusCode::CONFLICT, TEXTS.at("busy").words()),
            Some(gone) if gone.is_empty() => {
                Said::error(StatusCode::NOT_FOUND, TEXTS.at("missing").words())
            }
            Some(_) => Said::json(StatusCode::OK, &json!({})),
        })
    }

    pub(super) fn delete_chats(&self, asked: &Asked<'_>, user: &Identity) -> Answer {
        let chosen = asked.body.get("chats").and_then(Value::as_array);
        let keys: Option<Vec<String>> = chosen.and_then(|chosen| {
            let keys = chosen
                .iter()
                .map(|key| key.as_str().filter(|key| is_id(key)));
            keys.map(|key| key.map(str::to_owned)).collect()
        });
        let Some(keys) = keys.filter(|keys| (1..=MOST_CHATS).contains(&keys.len())) else {
            return Ok(Said::error(
                StatusCode::BAD_REQUEST,
                TEXTS.at("choose").words(),
            ));
        };
        let gone = match self.delete(user, &keys) {
            Ok(gone) => gone,
            Err(error) => return Ok(kept(asked, user, &error, "all_kept")),
        };
        Ok(match gone {
            None => Said::error(StatusCode::CONFLICT, TEXTS.at("busy").words()),
            Some(gone) => Said::json(StatusCode::OK, &json!({"deleted": gone})),
        })
    }

    /// Deletes chats with what waits in them. Returns the ones that were there, or `None` while a
    /// request of the account runs or waits.
    fn delete(&self, user: &Identity, keys: &[String]) -> anyhow::Result<Option<Vec<String>>> {
        let profile = &user.profile;
        if self.life.line.holds(profile) {
            return Ok(None);
        }
        for key in keys {
            self.life.forget_tasks(profile, key);
        }
        let mut gone = self.chats.of(profile).delete(keys)?;
        for key in keys {
            if self.life.queues.drop_chat(profile, key) && !gone.contains(key) {
                gone.push(key.clone());
            }
        }
        Ok(Some(gone))
    }
}

/// Nothing was deleted. Python would not know what waits in the chats, so it is not asked.
fn kept(asked: &Asked<'_>, user: &Identity, error: &anyhow::Error, words: &str) -> Said {
    told::not_deleted(asked.request, &user.profile, error);
    Said::error(StatusCode::INTERNAL_SERVER_ERROR, TEXTS.at(words).words())
}

/// Whether `words` can name a chat or a picture: 32 small hex digits.
pub fn is_id(words: &str) -> bool {
    words.len() == 32
        && words
            .bytes()
            .all(|byte| matches!(byte, b'0'..=b'9' | b'a'..=b'f'))
}

/// A title as it is kept: one line of plain text, or `None` when it is empty or too long.
fn title(typed: &str) -> Option<String> {
    if typed.chars().count() > LONGEST_TITLE * 4 {
        return None;
    }
    let title = plain_line(typed);
    (1..=LONGEST_TITLE)
        .contains(&title.chars().count())
        .then_some(title)
}
