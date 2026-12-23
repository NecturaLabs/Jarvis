//! What each account used of its tier's limits, and the owner's changes to them (ADR 0061).
//!
//! An account's five hours start at its first call. Its week resets at a fixed time set by its
//! first use. The rules are those of `webchat/usage.py`.

use rusqlite::{OptionalExtension as _, Transaction, params};
use serde::Deserialize;
use serde_json::{Value, json};

use super::{Db, MADE, clock};

const WINDOW: jarvis_contracts::Json = jarvis_contracts::LIMITS.at("usage_window");
const HOUR: f64 = WINDOW.at("transfer_s").number();
const FIVE_HOURS: f64 = WINDOW.at("five_hours_s").number();
const WEEK: f64 = WINDOW.at("week_s").number();
const PAUSED: &str = jarvis_contracts::TEXTS.at("gateway").at("paused").words();
/// Who the record of changes names, for one made on the page and one made on the server.
pub const ON_THE_PAGE: &str = "owner on Jarvis web";
pub const ON_THE_SERVER: &str = "server command";

pub const TIERS: [&str; 4] = jarvis_contracts::CHOICES.at("usage_tier").names();

/// One tier's limits in tokens; without one there is no limit.
#[derive(Clone, Copy, Default, Deserialize)]
pub struct Tier {
    five_hours: Option<i64>,
    week: Option<i64>,
}

/// The default allows nothing: it is for work that asks for no limit.
#[derive(Default, Deserialize)]
pub struct Limits {
    t1: Tier,
    t2: Tier,
    t3: Tier,
    upload_bytes_per_hour: i64,
    download_bytes_per_hour: i64,
    /// The share of a limit from which people are warned.
    pub warn_at: f64,
    /// The most tokens one call may write.
    pub reply_tokens: i64,
    /// What a prompt token counts that the model server had in its cache.
    cached_weight: f64,
}

pub struct Usage {
    pub db: Db,
    pub limits: Limits,
    /// Who the record names for the changes made with this.
    pub actor: &'static str,
}

/// What is kept of an account's use.
#[derive(Default)]
struct Row {
    tier: Option<String>,
    paused: bool,
    five: (Option<f64>, i64),
    anchor: Option<f64>,
    week: (Option<f64>, i64),
    upload: (Option<f64>, i64),
    download: (Option<f64>, i64),
}

fn window(used: i64, limit: Option<i64>, resets: Option<f64>) -> Value {
    json!({"used": used, "limit": limit, "resets": resets})
}

/// A window of `length` from its first use, and an empty one once that has passed.
fn rolling((start, used): (Option<f64>, i64), length: f64, limit: Option<i64>, now: f64) -> Value {
    match start.map(|start| start + length) {
        Some(resets) if now < resets => window(used, limit, Some(resets)),
        _ => window(0, limit, None),
    }
}

/// The most tokens one call may report: more is a damaged count.
const MOST_TOKENS: i64 = 10_000_000;

/// What one call used, as the model server says it.
#[derive(Clone, Copy, Debug, Default, PartialEq)]
pub struct Spent {
    pub prompt: i64,
    pub completion: i64,
    pub cached: i64,
}

impl Spent {
    /// Reads an OpenAI `usage` object. A count that cannot be is none.
    pub fn read(usage: &Value) -> Self {
        let count = |value: &Value| {
            let count = value.as_i64();
            count.filter(|count| (0..=MOST_TOKENS).contains(count))
        };
        let count = |value: &Value| count(value).unwrap_or_default();
        let prompt = count(&usage["prompt_tokens"]);
        Self {
            prompt,
            completion: count(&usage["completion_tokens"]),
            cached: count(&usage["prompt_tokens_details"]["cached_tokens"]).min(prompt),
        }
    }

    /// The tokens that count against a limit.
    #[expect(clippy::cast_precision_loss, clippy::cast_possible_truncation)]
    fn counted(&self, cached_weight: f64) -> i64 {
        let fresh = (self.prompt - self.cached) as f64;
        (fresh + self.cached as f64 * cached_weight + self.completion as f64).ceil() as i64
    }
}

/// The token windows of an account's use, by their name and what people call them.
const WINDOWS: [(&str, &str, &str); 2] =
    [("five", "five_hours", "5-hour"), ("week", "week", "weekly")];

/// The full window that ends last, and when: the one that keeps the account out.
pub fn blocking(used: &Value) -> Option<(&'static str, f64)> {
    let mut last: Option<(&'static str, f64)> = None;
    for (name, of, _) in WINDOWS {
        let window = &used[of];
        let limit = window["limit"].as_i64();
        let is_full = limit.is_some_and(|limit| window["used"].as_i64() >= Some(limit));
        if let (true, Some(resets)) = (is_full, window["resets"].as_f64())
            && last.is_none_or(|(_, before)| resets > before)
        {
            last = Some((name, resets));
        }
    }
    last
}

/// Why a call is refused while a window is full, which is for `left` seconds yet.
pub fn limit_words(window: &str, left: f64) -> String {
    let called = WINDOWS.iter().find(|(name, ..)| *name == window);
    let called = called.map_or(window, |(.., called)| called);
    let left = in_words(left);
    format!("You've reached your {called} limit. It resets in {left}.")
}

/// A warning once a window is past the share `warn_at` of its limit and not yet full.
#[expect(clippy::cast_precision_loss)]
pub fn warning(used: &Value, warn_at: f64) -> Option<String> {
    WINDOWS.iter().rev().find_map(|(_, of, called)| {
        let window = &used[*of];
        let (used, limit) = (window["used"].as_i64()?, window["limit"].as_i64()?);
        let share = used as f64 / limit as f64;
        let near = used < limit && share >= warn_at;
        near.then(|| format!("You've used {:.0}% of your {called} limit.", share * 100.0))
    })
}

/// Which way a transfer goes, as the account sees it.
#[derive(Clone, Copy, Debug)]
pub enum Way {
    Up,
    Down,
}

/// A wait as `3 d 4 h`, `1 h 12 min` or `5 min`, a minute at least.
#[expect(clippy::cast_possible_truncation)]
fn in_words(seconds: f64) -> String {
    let minutes = ((seconds / 60.0).ceil() as i64).max(1);
    let (days, hours, minutes) = (minutes / 1440, minutes % 1440 / 60, minutes % 60);
    match (days, hours, minutes) {
        (0, 0, minutes) => format!("{minutes} min"),
        (0, hours, 0) => format!("{hours} h"),
        (0, hours, minutes) => format!("{hours} h {minutes} min"),
        (days, 0, _) => format!("{days} d"),
        (days, hours, _) => format!("{days} d {hours} h"),
    }
}

impl Usage {
    /// Makes the file and its tables, or adds what one of an earlier release lacks.
    pub fn prepare(&self) -> anyhow::Result<()> {
        self.db.prepare(&MADE.usage)?;
        self.db.narrow();
        Ok(())
    }

    /// The account's tier and windows now. `is_owner` is asked when it has no tier of its own.
    pub fn of(
        &self,
        profile: &str,
        is_owner: impl FnOnce() -> anyhow::Result<bool>,
    ) -> anyhow::Result<Value> {
        let row = self.db.read(|db| row(db, profile))?;
        let set = row.tier.as_deref();
        let tier = match TIERS.into_iter().find(|tier| Some(*tier) == set) {
            Some(tier) => tier,
            None if is_owner()? => "T0",
            None => "T1",
        };
        Ok(self.windows(tier, &row, clock()))
    }

    /// Why the account may ask nothing of the model now.
    pub fn refusal(
        &self,
        profile: &str,
        is_owner: impl FnOnce() -> anyhow::Result<bool>,
    ) -> anyhow::Result<Option<String>> {
        let used = self.of(profile, is_owner)?;
        if used["paused"] == true {
            return Ok(Some(PAUSED.to_owned()));
        }
        let full = blocking(&used);
        Ok(full.map(|(window, resets)| limit_words(window, resets - clock())))
    }

    fn windows(&self, tier: &str, row: &Row, now: f64) -> Value {
        let limits = match tier {
            "T1" => self.limits.t1,
            "T2" => self.limits.t2,
            "T3" => self.limits.t3,
            _ => Tier::default(),
        };
        let bytes = |most: i64| (tier != "T0").then_some(most);
        let week = match row.anchor {
            None => window(0, limits.week, None),
            Some(anchor) => {
                let start = anchor + ((now - anchor) / WEEK).floor() * WEEK;
                let (counted, used) = row.week;
                let used = if counted == Some(start) { used } else { 0 };
                window(used, limits.week, Some(start + WEEK))
            }
        };
        json!({
            "tier": tier,
            "paused": row.paused,
            "five_hours": rolling(row.five, FIVE_HOURS, limits.five_hours, now),
            "week": week,
            "upload": rolling(row.upload, HOUR, bytes(self.limits.upload_bytes_per_hour), now),
            "download":
                rolling(row.download, HOUR, bytes(self.limits.download_bytes_per_hour), now),
        })
    }

    /// Counts `amount` bytes of a transfer `by` the page or a computer, or only asks. `Some` says why they are too many now, and
    /// when the hour ends: then nothing is counted.
    pub fn transfer(
        &self,
        profile: &str,
        way: Way,
        amount: i64,
        by: Option<&str>,
        is_owner: impl FnOnce() -> anyhow::Result<bool>,
    ) -> anyhow::Result<Option<(String, Option<f64>)>> {
        if amount <= 0 {
            return Ok(None);
        }
        let tier = self.db.read(|db| row(db, profile))?.tier;
        let is_free = match TIERS
            .into_iter()
            .find(|known| tier.as_deref() == Some(*known))
        {
            Some(tier) => tier == "T0",
            None => is_owner()?,
        };
        let (name, limit, sql) = match way {
            Way::Up => (
                "upload",
                self.limits.upload_bytes_per_hour,
                "INSERT INTO account (profile, upload_start, upload_used) VALUES (?, ?, ?) \
                 ON CONFLICT(profile) DO UPDATE SET \
                 upload_start = excluded.upload_start, upload_used = excluded.upload_used",
            ),
            Way::Down => (
                "download",
                self.limits.download_bytes_per_hour,
                "INSERT INTO account (profile, download_start, download_used) VALUES (?, ?, ?) \
                 ON CONFLICT(profile) DO UPDATE SET \
                 download_start = excluded.download_start, download_used = excluded.download_used",
            ),
        };
        self.db.change(|db| {
            let now = clock();
            let row = row(db, profile)?;
            let (start, used) = match way {
                Way::Up => row.upload,
                Way::Down => row.download,
            };
            let start = start.filter(|start| now < start + HOUR);
            let used = if start.is_some() { used } else { 0 };
            if !is_free && used + amount > limit {
                let resets = start.map(|start| start + HOUR);
                let words = match resets {
                    None => format!("That {name} is larger than your hourly {name} limit."),
                    Some(resets) => format!(
                        "You've reached your hourly {name} limit. It resets in {}.",
                        in_words(resets - now)
                    ),
                };
                return Ok(Some((words, resets)));
            }
            if let Some(by) = by {
                db.execute(sql, params![profile, start.unwrap_or(now), used + amount])?;
                db.execute(
                    "INSERT INTO transfer (at, profile, direction, bytes, source) \
                     VALUES (?, ?, ?, ?, ?)",
                    params![now, profile, name, amount, by],
                )?;
            }
            Ok(None)
        })
    }

    /// Counts a call's tokens. A window that had not begun, or had ended, begins with it.
    pub fn record(
        &self,
        profile: &str,
        spent: Spent,
        computer: &str,
        channel: &str,
    ) -> anyhow::Result<()> {
        let now = clock();
        let counted = spent.counted(self.limits.cached_weight);
        self.db.change(|db| {
            let row = row(db, profile)?;
            let (five, five_used) = match row.five {
                (Some(start), used) if now < start + FIVE_HOURS => (start, used),
                _ => (now, 0),
            };
            let anchor = row.anchor.unwrap_or(now);
            let week = anchor + ((now - anchor) / WEEK).floor() * WEEK;
            let (counted_week, week_used) = row.week;
            let week_used = if counted_week == Some(week) {
                week_used
            } else {
                0
            };
            db.execute(
                "INSERT INTO account (profile, five_start, five_used, week_anchor, week_start, \
                 week_used) VALUES (?, ?, ?, ?, ?, ?) ON CONFLICT(profile) DO UPDATE SET \
                 five_start = excluded.five_start, five_used = excluded.five_used, \
                 week_anchor = excluded.week_anchor, week_start = excluded.week_start, \
                 week_used = excluded.week_used",
                params![
                    profile,
                    five,
                    five_used + counted,
                    anchor,
                    week,
                    week_used + counted
                ],
            )?;
            db.execute(
                "INSERT INTO call (at, profile, device, channel, prompt, completion, cached, \
                 counted) VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
                params![
                    now,
                    profile,
                    computer,
                    channel,
                    spent.prompt,
                    spent.completion,
                    spent.cached,
                    counted
                ],
            )?;
            Ok(())
        })
    }

    pub fn paused(&self, profile: &str) -> anyhow::Result<bool> {
        Ok(self.db.read(|db| row(db, profile))?.paused)
    }

    /// When the account last made a call, if it ever did.
    pub fn last_active(&self, profile: &str) -> anyhow::Result<Option<f64>> {
        self.db.read(|db| {
            db.prepare_cached("SELECT MAX(at) FROM call WHERE profile = ?")?
                .query_row([profile], |row| row.get(0))
        })
    }

    /// The owner's latest changes: who changed what, and when.
    pub fn changes(&self, most: i64) -> anyhow::Result<Vec<Value>> {
        self.db.read(|db| {
            db.prepare_cached(
                "SELECT at, actor, profile, action, detail FROM change ORDER BY id DESC LIMIT ?",
            )?
            .query_map([most], |row| {
                let words = |at| row.get::<_, String>(at);
                Ok(json!({
                    "at": row.get::<_, f64>(0)?,
                    "actor": words(1)?,
                    "profile": words(2)?,
                    "action": words(3)?,
                    "detail": words(4)?,
                }))
            })?
            .collect()
        })
    }

    /// Gives each profile `tier`, all or none.
    pub fn set_tier(&self, profiles: &[&str], tier: &str) -> anyhow::Result<()> {
        self.db.change(|db| {
            for profile in profiles {
                db.execute(
                    "INSERT INTO account (profile, tier) VALUES (?, ?) \
                     ON CONFLICT(profile) DO UPDATE SET tier = excluded.tier",
                    [profile, tier],
                )?;
                self.note(db, profile, "tier", tier)?;
            }
            Ok(())
        })
    }

    pub fn pause(&self, profile: &str, paused: bool) -> anyhow::Result<()> {
        self.db.change(|db| {
            db.execute(
                "INSERT INTO account (profile, paused) VALUES (?, ?) \
                 ON CONFLICT(profile) DO UPDATE SET paused = excluded.paused",
                params![profile, paused],
            )?;
            self.note(db, profile, if paused { "pause" } else { "resume" }, "")
        })
    }

    /// Empties a window of each profile and notes it, all or none. False when there is no such
    /// window. A week starts over at its fixed time all the same.
    pub fn reset(&self, profiles: &[&str], window: &str) -> anyhow::Result<bool> {
        let set = match window {
            "all" => {
                "five_start = NULL, five_used = 0, week_used = 0, upload_start = NULL, \
                 upload_used = 0, download_start = NULL, download_used = 0"
            }
            "five" => "five_start = NULL, five_used = 0",
            "week" => "week_used = 0",
            "upload" => "upload_start = NULL, upload_used = 0",
            "download" => "download_start = NULL, download_used = 0",
            _ => return Ok(false),
        };
        self.db.change(|db| {
            for profile in profiles {
                let statement = format!("UPDATE account SET {set} WHERE profile = ?");
                db.prepare_cached(&statement)?.execute([profile])?;
                self.note(db, profile, "reset", window)?;
            }
            Ok(())
        })?;
        Ok(true)
    }

    /// The share of prompt tokens the model server had in its cache since then, if there were any.
    #[expect(clippy::cast_precision_loss)]
    pub fn cache_share(&self, since: f64) -> anyhow::Result<Option<f64>> {
        let (prompt, cached): (i64, i64) = self.db.read(|db| {
            db.query_row(
                "SELECT COALESCE(SUM(prompt), 0), COALESCE(SUM(cached), 0) FROM call WHERE at >= ?",
                [since],
                |row| Ok((row.get(0)?, row.get(1)?)),
            )
        })?;
        Ok((prompt != 0).then(|| cached as f64 / prompt as f64))
    }

    fn note(
        &self,
        db: &Transaction<'_>,
        profile: &str,
        action: &str,
        detail: &str,
    ) -> rusqlite::Result<()> {
        db.execute(
            "INSERT INTO change (at, actor, profile, action, detail) VALUES (?, ?, ?, ?, ?)",
            params![clock(), self.actor, profile, action, detail],
        )?;
        Ok(())
    }
}

fn row(db: &Transaction<'_>, profile: &str) -> rusqlite::Result<Row> {
    let found = db
        .prepare_cached(
            "SELECT tier, paused, five_start, five_used, week_anchor, week_start, week_used, \
             upload_start, upload_used, download_start, download_used \
             FROM account WHERE profile = ?",
        )?
        .query_row([profile], |row| {
            Ok(Row {
                tier: row.get(0)?,
                paused: row.get(1)?,
                five: (row.get(2)?, row.get(3)?),
                anchor: row.get(4)?,
                week: (row.get(5)?, row.get(6)?),
                upload: (row.get(7)?, row.get(8)?),
                download: (row.get(9)?, row.get(10)?),
            })
        })
        .optional()?;
    Ok(found.unwrap_or_default())
}

#[cfg(test)]
mod tests {
    use super::*;
    use crate::trials::Kept;

    fn usage(kept: &Kept) -> Usage {
        kept.db().prepare(&MADE.usage).unwrap();
        let limits = json!({
            "t1": {"five_hours": 10, "week": 100}, "t2": {"five_hours": null, "week": 5},
            "t3": {"five_hours": null, "week": null},
            "upload_bytes_per_hour": 7, "download_bytes_per_hour": 8, "warn_at": 0.8,
            "reply_tokens": 5, "cached_weight": 0.1,
        });
        Usage {
            db: kept.db(),
            limits: serde_json::from_value(limits).unwrap(),
            actor: ON_THE_SERVER,
        }
    }

    #[test]
    fn a_window_ends_at_its_time_and_a_week_keeps_its_own() {
        let kept = Kept::new("");
        let usage = usage(&kept);
        let row = Row {
            five: (Some(1000.0), 4),
            anchor: Some(1000.0),
            week: (Some(1000.0), 9),
            upload: (Some(1000.0), 2),
            ..Row::default()
        };
        let at = |now: f64| usage.windows("T1", &row, now);
        assert_eq!(at(1000.0 + FIVE_HOURS - 1.0)["five_hours"]["used"], 4);
        assert_eq!(
            at(1000.0 + FIVE_HOURS)["five_hours"],
            window(0, Some(10), None)
        );
        assert_eq!(
            at(1000.0 + HOUR - 1.0)["upload"],
            window(2, Some(7), Some(4600.0))
        );
        assert_eq!(
            at(1000.0 + WEEK - 1.0)["week"],
            window(9, Some(100), Some(1000.0 + WEEK))
        );
        let next = window(0, Some(100), Some(1000.0 + 2.0 * WEEK));
        assert_eq!(at(1000.0 + WEEK)["week"], next);
        assert_eq!(
            usage.windows("T0", &row, 1000.0)["upload"]["limit"],
            Value::Null
        );
    }

    #[test]
    fn a_change_is_noted_and_an_account_without_a_tier_is_asked_about() {
        let kept = Kept::new("");
        let usage = usage(&kept);
        assert_eq!(usage.of("a", || Ok(true)).unwrap()["tier"], "T0");
        assert_eq!(usage.of("a", || Ok(false)).unwrap()["tier"], "T1");
        usage.set_tier(&["a"], "T2").unwrap();
        usage.pause("a", true).unwrap();
        assert!(usage.reset(&["a", "b"], "all").unwrap());
        assert!(!usage.reset(&["a"], "nothing").unwrap());
        let now = usage.of("a", || panic!("it has a tier")).unwrap();
        assert_eq!((&now["tier"], &now["paused"]), (&json!("T2"), &json!(true)));
        let changes = usage.changes(3).unwrap();
        let actions: Vec<_> = changes.iter().map(|change| &change["action"]).collect();
        assert_eq!(actions, ["reset", "reset", "pause"]);
    }
}
