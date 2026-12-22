//! The owner's pages: who may enter, and what each account uses.
//!
//! The accounts page is the owner's alone and is "not found" to anyone else, checked at every
//! request. It shows tiers, use and computers, never a workspace or a chat.

use std::collections::BTreeSet;

use http::StatusCode;
use serde_json::{Value, json};

use super::{AfterChange as _, Answer, Api, Asked, Said};
use crate::{
    link::Question,
    store::{
        access::{Identity, Kept},
        clock,
        usage::TIERS,
    },
};

const ACCOUNT: jarvis_contracts::Json = jarvis_contracts::TEXTS.at("account");
const CHANGES_SHOWN: i64 = 50;

fn not_the_owner() -> Said {
    let words = "Only the owner can manage the whitelist.";
    Said::error(StatusCode::FORBIDDEN, words)
}

fn bad(words: &str) -> Said {
    Said::error(StatusCode::BAD_REQUEST, words)
}

impl Api {
    fn list(&self) -> anyhow::Result<Value> {
        let listed = self.access.listed()?;
        let entries: Vec<_> = listed.into_iter().map(|person| person.entry).collect();
        let google = self.google.is_some();
        let providers = json!({"google": google, "discord": self.discord.is_some()});
        Ok(json!({"entries": entries, "providers": providers}))
    }

    pub(super) fn access(&self, _: &Asked<'_>, user: &Identity) -> Answer {
        if !user.owner {
            return Ok(not_the_owner());
        }
        Ok(Said::json(StatusCode::OK, &self.list()?))
    }

    pub(super) fn allow(&self, asked: &Asked<'_>, user: &Identity) -> Answer {
        if !user.owner {
            return Ok(not_the_owner());
        }
        let (Some(provider), Some(account)) = (asked.words("provider"), asked.words("account"))
        else {
            return Ok(bad("Choose a provider and enter an account."));
        };
        let Some((id, already)) = self.access.approve(provider, account)? else {
            return Ok(bad(match provider {
                "google" => ACCOUNT.at("google").words(),
                "discord" => ACCOUNT.at("discord").words(),
                _ => "Choose Google or Discord.",
            }));
        };
        let mut list = self.list().after_change()?;
        let mut said = json!({"id": id, "already_approved": already});
        for part in ["entries", "providers"] {
            said[part] = list[part].take();
        }
        Ok(Said::json(StatusCode::OK, &said))
    }

    pub(super) fn revoke(&self, asked: &Asked<'_>, user: &Identity) -> Answer {
        if !user.owner {
            return Ok(not_the_owner());
        }
        let target = asked.words("id").or_else(|| asked.words("account"));
        let (Some(provider), Some(target)) = (asked.words("provider"), target) else {
            return Ok(bad("Choose an account to revoke."));
        };
        let profiles = match self.access.revoke(provider, target, &user.profile)? {
            Ok(profiles) => profiles,
            Err(Kept::Invalid) => return Ok(bad("Enter a valid account to revoke.")),
            Err(Kept::Missing(words)) => return Ok(Said::error(StatusCode::NOT_FOUND, words)),
            Err(Kept::Forbidden(words)) => return Ok(bad(words)),
        };
        let list = self.list();
        // What they run is stopped even when their computers could not be signed out.
        let signed_out: Vec<_> = profiles
            .iter()
            .map(|profile| self.devices.revoke_profile(profile))
            .collect();
        self.ask(Question::StopProfiles {
            profiles: &profiles,
        })
        .after_change()?;
        for result in signed_out {
            result.after_change()?;
        }
        Ok(Said::json(StatusCode::OK, &list.after_change()?))
    }

    pub(super) fn accounts(&self, user: &Identity) -> Answer {
        if !user.owner {
            return Ok(Said::error(StatusCode::NOT_FOUND, "Page not found."));
        }
        let mut rows = Vec::new();
        for person in self.access.listed()? {
            let of = &person.entry;
            for profile in &person.profiles {
                let computers = self.devices.computers(profile)?;
                let computers: Vec<_> = computers.iter().map(|one| one.entry()).collect();
                rows.push(json!({
                    "profile": profile,
                    "label": if of["label"] == "" { &of["id"] } else { &of["label"] },
                    "provider": of["provider"],
                    "avatar": of["avatar"],
                    "owner": of["owner"],
                    "usage": self.usage_of(profile)?,
                    "last_active": self.usage.last_active(profile)?,
                    "computers": computers,
                }));
            }
        }
        let changes = self.usage.changes(CHANGES_SHOWN)?;
        let page = json!({"accounts": rows, "changes": changes, "now": clock()});
        Ok(Said::json(StatusCode::OK, &page))
    }

    pub(super) fn change_account(&self, asked: &Asked<'_>, user: &Identity) -> Answer {
        if !user.owner {
            return self.accounts(user);
        }
        let known: BTreeSet<String> = self
            .access
            .listed()?
            .into_iter()
            .flat_map(|person| person.profiles)
            .collect();
        let what = asked.wanted.path.trim_start_matches("/api/accounts/");
        let window = asked.words("window").unwrap_or_default();
        let wrong = if what == "reset-all" {
            let names: BTreeSet<_> = asked.body.keys().map(String::as_str).collect();
            let confirmed = asked.body.get("confirm") == Some(&Value::Bool(true));
            if !confirmed || names != BTreeSet::from(["confirm", "window"]) {
                return Ok(bad("Confirm the reset for everyone."));
            }
            let known: Vec<_> = known.iter().map(String::as_str).collect();
            self.reset(&known, window)?
        } else {
            let profile = asked.words("profile").unwrap_or_default();
            if !known.contains(profile) {
                return Ok(bad("Choose an account."));
            }
            match what {
                "tier" => self.set_tier(profile, asked.words("tier"))?,
                "reset" => self.reset(&[profile], window)?,
                "pause" => match asked.body.get("paused").and_then(Value::as_bool) {
                    Some(paused) => {
                        self.usage.pause(profile, paused)?;
                        ""
                    }
                    None => "Say whether to pause the account.",
                },
                _ => self.unlink(profile, asked.body.get("computer"))?,
            }
        };
        if !wrong.is_empty() {
            return Ok(bad(wrong));
        }
        match self.accounts(user) {
            Err(super::Halt::HandOn) => Err(super::Halt::Broken(anyhow::anyhow!(
                "an account was changed and the page could not be read"
            ))),
            page => page,
        }
    }

    fn set_tier(&self, profile: &str, tier: Option<&str>) -> anyhow::Result<&'static str> {
        let Some(tier) = tier.filter(|tier| TIERS.contains(tier)) else {
            return Ok("Choose a tier from T0 to T3.");
        };
        self.usage.set_tier(profile, tier)?;
        Ok("")
    }

    fn reset(&self, profiles: &[&str], window: &str) -> anyhow::Result<&'static str> {
        Ok(if self.usage.reset(profiles, window)? {
            ""
        } else {
            "Choose a usage window or all counters."
        })
    }

    /// Signs out one computer of an account, or all of them when none is named.
    fn unlink(&self, profile: &str, computer: Option<&Value>) -> anyhow::Result<&'static str> {
        let computer = match computer {
            None | Some(Value::Null) => {
                self.devices.revoke_profile(profile)?;
                return Ok("");
            }
            Some(computer) => computer.as_str().unwrap_or_default(),
        };
        Ok(if self.devices.revoke(computer, profile)? {
            ""
        } else {
            "That computer is not signed in to this account."
        })
    }
}
