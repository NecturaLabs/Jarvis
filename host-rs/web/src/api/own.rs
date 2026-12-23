//! What an account sees and changes of itself.

use std::cmp::Reverse;

use http::StatusCode;
use serde_json::{Value, json};

use super::{Answer, Api, Asked, SESSION_COOKIE, Said, subject};
use crate::{
    link::Question,
    query::Query,
    store::{
        access::{Browser, COOKIE_SECONDS, Identity},
        clock,
        devices::Refused,
        settings,
    },
    words::TEXTS,
};

const WRONG_CODES: &str = TEXTS.at("device_wrong_codes").words();
const TOO_MANY: &str = TEXTS.at("device_most").words();

impl Api {
    pub(super) fn me(&self, asked: &Asked<'_>) -> Answer {
        let query = Query::read(&asked.call.query, 4).unwrap_or_default();
        let opens = query.is("init", "1");
        let user = self.identity(asked)?;
        let user = user.as_ref();
        if let Some(user) = user
            && self.turns_away(&user.profile)?
        {
            return Ok(super::closed());
        }
        let consented = match user {
            Some(user) => self.consent.accepted(&user.profile)?,
            None => false,
        };
        if user.is_some() {
            let session = asked.session();
            self.access.saw_browser(&session, &asked.call.agent)?;
        }
        let member = user.filter(|_| consented);
        let can = self.ask(Question::Abilities {
            profile: member.map(|user| user.profile.as_str()),
            opens: opens && member.is_some(),
        })?;
        let mut me = json!({
            "subject": user.map(subject),
            "name": user.map(|user| &user.name),
            "avatar": user.map_or("", |user| &user.avatar),
            "owner": user.is_some_and(|user| user.owner),
            "local": self.access.is_local,
            "login": {"discord": self.discord.is_some(), "google": self.google.is_some()},
            "sandbox": can["sandbox"],
            "speech": self.speech.is_some(),
            "hands_free": self.speech.as_ref().is_some_and(|speech| speech.can_wake()),
            "vision": can["vision"],
            "terms": self.consent.version,
            "consented": consented,
        });
        if let Some(user) = member {
            me["preferences"] = self.settings(user).into();
            me["context_window"] = can["context_window"].clone();
            me["file_rename"] = can["sandbox"].clone();
            me["file_edit"] = can["sandbox"].clone();
            me["spotify"] = can["spotify"].clone();
            if !self.access.is_local {
                me["linked_signins"] = self.access.providers(&user.profile)?.into();
            }
            if let Some(run) = self.life.run_of(&user.profile, None) {
                me["run"] = run.feed.info();
            }
        }
        if opens {
            me["status"] = self.status()?;
        }
        if let Some(user) = member.filter(|_| opens) {
            me["chats"] = self.chats_of(user)?;
            me["assistant"] = can["assistant"].clone();
            if !self.access.is_local {
                me["usage"] = self.usage_of(&user.profile)?;
            }
            if let Some(chat) = query.first("chat") {
                let chat = self.chat_of(user, chat, query.is("paged", "1"))?;
                me["active"] = chat.unwrap_or_default();
            }
        }
        let said = Said::json(StatusCode::OK, &me);
        if user.is_some() {
            self.with_cookie(asked, said)
        } else {
            Ok(said)
        }
    }

    /// Gives a signed-in browser its cookie again when that is due. This comes last: nothing may
    /// fail once it is noted that the browser gets it.
    fn with_cookie(&self, asked: &Asked<'_>, mut said: Said) -> Answer {
        if self
            .access
            .cookie_due(&asked.session(), &asked.call.agent)?
        {
            let token = asked.cookie(SESSION_COOKIE);
            let cookie = asked.set_cookie(SESSION_COOKIE, token, COOKIE_SECONDS);
            said.extra.push(cookie);
        }
        Ok(said)
    }

    pub(super) fn preferences(&self, asked: &Asked<'_>, user: &Identity) -> Answer {
        // A page left open while another account signed in still shows the first one's settings.
        if asked.words("subject") != Some(&subject(user)) {
            let words = TEXTS.at("account_changed").words();
            return Ok(Said::error(StatusCode::CONFLICT, words));
        }
        let chosen = asked.body.get("preferences").unwrap_or(&Value::Null);
        let folder = self.chats.profiles.join(&user.profile);
        Ok(match settings::change(&folder, &self.settings, chosen) {
            Ok(Some(kept)) => Said::json(StatusCode::OK, &json!({"preferences": kept})),
            Ok(None) => Said::error(StatusCode::BAD_REQUEST, TEXTS.at("unknown_setting").words()),
            Err(_) => Said::error(
                StatusCode::INTERNAL_SERVER_ERROR,
                TEXTS.at("not_saved").words(),
            ),
        })
    }

    pub(super) fn usage(&self, asked: &Asked<'_>, user: &Identity) -> Answer {
        let mut page = json!({"usage": self.usage_of(&user.profile)?, "now": clock()});
        if asked.call.query == "status=1" {
            page["status"] = self.status()?;
            page["subject"] = subject(user).into();
            page["preferences"] = self.settings(user).into();
            // A page left open asks for nothing else.
            return self.with_cookie(asked, Said::json(StatusCode::OK, &page));
        }
        Ok(Said::json(StatusCode::OK, &page))
    }

    pub(super) fn usage_of(&self, profile: &str) -> anyhow::Result<Value> {
        self.usage.of(profile, || self.access.is_owner(profile))
    }

    /// The account's signed-in browsers and computers: the asking one, then the latest used.
    pub(super) fn devices_of(&self, asked: &Asked<'_>, user: &Identity) -> anyhow::Result<Value> {
        let session = asked.session();
        let browser = |browser: Browser| {
            let current = browser.key == session;
            let shown = json!({
                "id": browser.id(),
                "kind": "browser",
                "name": browser.name,
                "system": browser.system,
                "version": "",
                "seen": browser.seen,
                "current": current,
            });
            (Reverse((current, browser.seen)), shown)
        };
        let browsers = self.access.browsers(&user.profile)?;
        let mut devices: Vec<_> = browsers.into_iter().map(browser).collect();
        for computer in self.devices.computers(&user.profile)? {
            let mut shown = computer.entry();
            shown["kind"] = "computer".into();
            shown["current"] = false.into();
            devices.push((Reverse((false, computer.seen)), shown));
        }
        devices.sort_by_key(|(order, _)| *order);
        let devices: Vec<_> = devices.into_iter().map(|(_, shown)| shown).collect();
        Ok(json!({"devices": devices}))
    }

    pub(super) fn device_code(&self, asked: &Asked<'_>, _: &Identity) -> Answer {
        let code = asked.words("code").unwrap_or_default();
        Ok(match self.devices.waiting(code, &asked.session())? {
            Err(refused) => no(&refused),
            Ok(None) => not_waiting(),
            Ok(Some(waiting)) => Said::json(
                StatusCode::OK,
                &json!({
                    "name": waiting.name,
                    "system": waiting.system,
                    "version": waiting.version,
                    "expires": waiting.expires,
                }),
            ),
        })
    }

    pub(super) fn decide(&self, asked: &Asked<'_>, user: &Identity, allow: bool) -> Answer {
        let code = asked.words("code").unwrap_or_default();
        let session = asked.session();
        let decided = self.devices.decide(code, &session, &user.profile, allow)?;
        Ok(match decided {
            Err(refused) => no(&refused),
            Ok(false) => not_waiting(),
            Ok(true) => Said::json(StatusCode::OK, &json!({"allowed": allow})),
        })
    }

    pub(super) fn revoke_device(&self, asked: &Asked<'_>, user: &Identity) -> Answer {
        let id = asked.words("id").unwrap_or_default();
        let browsers = self.access.browsers(&user.profile)?;
        if let Some(browser) = browsers.iter().find(|browser| browser.id() == id) {
            self.end_session(&user.profile, &browser.key)?;
        } else if !self.devices.revoke(id, &user.profile)? {
            let words = TEXTS.at("device_gone").words();
            return Ok(Said::error(StatusCode::NOT_FOUND, words));
        }
        let devices = self.devices_of(asked, user);
        let devices = devices?;
        Ok(Said::json(StatusCode::OK, &devices))
    }
}

fn not_waiting() -> Said {
    let words = TEXTS.at("device_no_code").words();
    Said::error(StatusCode::NOT_FOUND, words)
}

fn no(refused: &Refused) -> Said {
    match refused {
        Refused::WrongCodes => Said::error(StatusCode::TOO_MANY_REQUESTS, WRONG_CODES),
        Refused::Busy => Said::error(StatusCode::CONFLICT, TOO_MANY),
    }
}
