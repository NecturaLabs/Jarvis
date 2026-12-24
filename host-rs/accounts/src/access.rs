//! Who may enter, the sign-ins they use, and the browser sessions open now.
//!
//! A person's email is kept as a hash alone.

use std::collections::{BTreeSet, HashMap};

use jarvis_records::bytes::{hashed, token};
use rusqlite::{OptionalExtension as _, Transaction, params};
use serde_json::{Value, json};

use super::{Db, MADE, limit, now};
use crate::words::{Patterns, TEXTS, lower, strip};

/// A session ends when it is unused for so long.
const IDLE_SECONDS: i64 = limit("session", "idle_s");
/// The most a browser keeps a cookie.
pub const COOKIE_SECONDS: i64 = limit("session", "cookie_s");
/// Safari, and so every browser on an iPhone, keeps a cookie that comes with a background request no
/// longer than this.
const COOKIE_LEAST_SECONDS: i64 = limit("session", "cookie_least_s");
/// A cookie is given again no more often than this.
const COOKIE_EVERY_SECONDS: i64 = limit("session", "cookie_every_s");
/// What a browser says that keeps every cookie in full. On an iPhone they say otherwise.
const KEEP_IN_FULL: [&str; 2] = jarvis_contracts::CHOICES.at("cookie_engine").list();
pub const FLOW_SECONDS: i64 = limit("session", "flow_s");
const LAST_SEEN_SECONDS: i64 = limit("session", "seen_s");
const MOST_FLOWS: i64 = limit("session", "flows");
const MOST_SESSIONS: i64 = limit("session", "per_sign_in");
const ACTIVE_PROFILE: &str = "JOIN approved_profile p ON p.profile = a.profile";

/// Who a session belongs to.
#[derive(Clone, Debug, PartialEq)]
pub struct Identity {
    pub principal: String,
    pub name: String,
    pub avatar: String,
    pub owner: bool,
    pub profile: String,
}

impl Identity {
    pub fn provider(&self) -> &'static str {
        provider_of(&self.principal)
    }
}

/// Who a provider says someone is.
#[derive(Debug, PartialEq)]
pub struct Verified {
    pub principal: String,
    pub name: String,
    pub avatar: String,
    pub email: String,
}

fn provider_of(principal: &str) -> &'static str {
    if principal.starts_with("google:") {
        "google"
    } else {
        "discord"
    }
}

/// A folder's name that says nothing of whose it is.
fn profile_of(principal: &str) -> String {
    format!("profile-{}", hashed(principal))
}

/// One signed-in browser.
pub struct Browser {
    pub key: String,
    pub name: String,
    pub system: String,
    pub seen: i64,
}

impl Browser {
    /// What the page calls this session: it opens nothing, and is not the session's hash.
    pub fn id(&self) -> String {
        format!("web-{}", &hashed(&format!("browser:{}", self.key))[..16])
    }
}

/// A person on the access list, with the profiles they sign in to.
pub struct Listed {
    pub entry: Value,
    pub profiles: Vec<String>,
}

/// Why an approval stays as it is.
#[derive(Debug, PartialEq)]
pub enum Kept {
    /// What was typed names no account.
    Invalid,
    Missing(&'static str),
    Forbidden(&'static str),
}

pub struct Access {
    pub db: Db,
    pub patterns: Patterns,
    /// Nobody signs in: whoever reaches the site is its one account, whose computer it runs on. Its file
    /// is never made.
    pub is_local: bool,
}

/// The one account of a site without sign-in. As a page shows it, it is no owner: there is nobody else
/// whose access it could change.
fn nobody() -> Identity {
    Identity {
        principal: String::new(),
        name: "Local".to_owned(),
        avatar: String::new(),
        owner: false,
        profile: "local".to_owned(),
    }
}

impl Access {
    /// Makes the file and its tables, or adds what one of an earlier release lacks.
    pub fn prepare(&self) -> anyhow::Result<()> {
        self.db.prepare(&MADE.access)
    }

    /// The account behind a session that is current and still approved. The session then lasts
    /// from now on. It stands even if that cannot be noted, as on a full disk.
    pub fn session(&self, key: &str) -> anyhow::Result<Option<Identity>> {
        if self.is_local {
            return Ok(Some(nobody()));
        }
        if key.is_empty() {
            return Ok(None);
        }
        let now = now();
        let found = self.db.read(|db| {
            db.prepare_cached(&format!(
                "SELECT s.principal, a.name, a.avatar, \
                 EXISTS(SELECT 1 FROM email_account o \
                 LEFT JOIN discord_access d ON d.principal = o.principal \
                 JOIN email_access g ON g.email = o.email \
                 WHERE o.profile = a.profile AND (d.owner = 1 OR \
                 (o.provider = 'google' AND g.permitted = 1 AND g.owner = 1))), \
                 a.profile, a.last_seen_at, b.seen FROM email_session s \
                 JOIN email_account a ON a.principal = s.principal \
                 LEFT JOIN session_browser b ON b.token = s.token \
                 LEFT JOIN session_cookie c ON c.token = s.token \
                 {ACTIVE_PROFILE} WHERE s.token = ? AND s.expires > ?"
            ))?
            .query_row(params![key, now], |row| {
                let user = Identity {
                    principal: row.get(0)?,
                    name: row.get(1)?,
                    avatar: row.get(2)?,
                    owner: row.get(3)?,
                    profile: row.get(4)?,
                };
                let seen: [Option<i64>; 2] = [row.get(5)?, row.get(6)?];
                Ok((user, seen))
            })
            .optional()
        })?;
        let Some((mut user, seen)) = found else {
            return Ok(None);
        };
        if user.profile.is_empty() {
            user.profile = profile_of(&user.principal);
        }
        let [account, browser] =
            seen.map(|seen| now - seen.unwrap_or_default() >= LAST_SEEN_SECONDS);
        if account || browser {
            let _ = self.db.change(|db| {
                if account {
                    db.execute(
                        "UPDATE email_account SET last_seen_at = ? WHERE principal = ?",
                        params![now, user.principal],
                    )?;
                }
                if browser {
                    // Selected, not given: a sign-out may have deleted the session just now.
                    db.execute(
                        "INSERT INTO session_browser \
                         SELECT token, '', '', ? FROM email_session WHERE token = ? \
                         ON CONFLICT(token) DO UPDATE SET seen = excluded.seen",
                        params![now, key],
                    )?;
                    db.execute(
                        "UPDATE email_session SET expires = ? WHERE token = ?",
                        params![now + IDLE_SECONDS, key],
                    )?;
                    db.execute("DELETE FROM email_session WHERE expires <= ?", [now])?;
                }
                Ok(())
            });
        }
        Ok(Some(user))
    }

    /// Remembers which browser a session is, by name and system alone.
    pub fn saw_browser(&self, key: &str, agent: &str) -> anyhow::Result<()> {
        if self.is_local {
            return Ok(());
        }
        let (name, system) = browser_of(agent);
        let known = self.db.read(|db| {
            db.prepare_cached("SELECT name, system FROM session_browser WHERE token = ?")?
                .query_row([key], |row| {
                    Ok(row.get_ref(0)?.as_str()? == name && row.get_ref(1)?.as_str()? == system)
                })
                .optional()
        })?;
        if known != Some(true) {
            self.db.change(|db| {
                db.execute(
                    "INSERT INTO session_browser \
                     SELECT token, ?, ?, ? FROM email_session WHERE token = ? \
                     ON CONFLICT(token) DO UPDATE SET name = excluded.name, \
                     system = excluded.system",
                    params![name, system, now(), key],
                )
            })?;
        }
        Ok(())
    }

    /// Whether a session's cookie is to be given again now. Notes that it is, or it waits for the
    /// next time.
    ///
    /// That is once a day and only where it then lasts longer, so none in use ever ends.
    pub fn cookie_due(&self, key: &str, agent: &str) -> anyhow::Result<bool> {
        if self.is_local {
            return Ok(false);
        }
        let keeps = if KEEP_IN_FULL.iter().any(|engine| agent.contains(engine)) {
            COOKIE_SECONDS
        } else {
            COOKIE_LEAST_SECONDS
        };
        let until = now() + keeps;
        let due = until - COOKIE_EVERY_SECONDS;
        let is_due = self.db.read(|db| {
            db.prepare_cached("SELECT 1 FROM session_cookie WHERE token = ? AND until <= ?")?
                .exists(params![key, due])
        })?;
        if !is_due {
            return Ok(false);
        }
        // Checked again: another request may have been given it just now.
        let given = self.db.change(|db| {
            db.execute(
                "UPDATE session_cookie SET until = ? WHERE token = ? AND until <= ?",
                params![until, key, due],
            )
        });
        Ok(given.is_ok_and(|given| given == 1))
    }

    /// The browsers signed in to a profile, the latest used first.
    pub fn browsers(&self, profile: &str) -> anyhow::Result<Vec<Browser>> {
        if self.is_local {
            return Ok(Vec::new());
        }
        self.db.read(|db| {
            db.prepare_cached(
                "SELECT s.token, COALESCE(b.name, ''), COALESCE(b.system, ''), \
                 COALESCE(b.seen, s.expires - ?) AS seen FROM email_session s \
                 JOIN email_account a ON a.principal = s.principal \
                 LEFT JOIN session_browser b ON b.token = s.token \
                 WHERE a.profile = ? AND s.expires > ? ORDER BY seen DESC, s.rowid DESC",
            )?
            .query_map(params![IDLE_SECONDS, profile, now()], |row| {
                Ok(Browser {
                    key: row.get(0)?,
                    name: row.get(1)?,
                    system: row.get(2)?,
                    seen: row.get(3)?,
                })
            })?
            .collect()
        })
    }

    pub fn close(&self, key: &str) -> anyhow::Result<()> {
        if self.is_local {
            return Ok(());
        }
        self.db
            .change(|db| db.execute("DELETE FROM email_session WHERE token = ?", [key]))?;
        Ok(())
    }

    /// Whether a Google account signs in with one of `addresses`, which are kept only as hashes.
    pub fn signs_in_as(
        &self,
        principal: &str,
        mut addresses: impl Iterator<Item = impl AsRef<str>>,
    ) -> anyhow::Result<bool> {
        let kept: Option<String> = self.db.read(|db| {
            db.prepare_cached(
                "SELECT email FROM email_account WHERE principal = ? AND provider = 'google'",
            )?
            .query_row([principal], |row| row.get(0))
            .optional()
        })?;
        Ok(kept.is_some_and(|kept| addresses.any(|address| hashed(address.as_ref()) == kept)))
    }

    /// The providers an account can sign in with.
    pub fn providers(&self, profile: &str) -> anyhow::Result<Vec<String>> {
        self.db.read(|db| {
            db.prepare_cached(
                "SELECT provider FROM email_account WHERE profile = ? ORDER BY provider",
            )?
            .query_map([profile], |row| row.get(0))?
            .collect()
        })
    }

    pub fn approved(&self, profile: &str) -> anyhow::Result<bool> {
        if self.is_local {
            return Ok(true);
        }
        self.db.read(|db| {
            db.prepare_cached("SELECT 1 FROM approved_profile WHERE profile = ?")?
                .exists([profile])
        })
    }

    /// Notes what the account did last, in a few words, for the owner's page.
    pub fn did(&self, profile: &str, what: &str) {
        if self.is_local || profile.is_empty() {
            return;
        }
        let _ = self.db.change(|db| {
            db.execute(
                "UPDATE email_account SET last_seen_at = ?1, \
                 last_activity_at = ?1, last_activity = ?2 WHERE profile = ?3",
                params![now(), what, profile],
            )?;
            Ok(())
        });
    }

    /// Whether no limit holds for the account, and a closed site is open to it.
    pub fn is_owner(&self, profile: &str) -> anyhow::Result<bool> {
        Ok(self.is_local || self.db.read(owners)?.contains(profile))
    }

    /// Remembers a sign-in at a provider that is under way.
    pub fn begin(&self, state: &str, exchange: &str) -> anyhow::Result<()> {
        let now = now();
        self.db.change(|db| {
            db.execute("DELETE FROM flow WHERE expires <= ?", [now])?;
            db.execute(
                "INSERT INTO flow VALUES (?, ?, ?)",
                params![hashed(state), exchange, now + FLOW_SECONDS],
            )?;
            // Those of a sign-in and the links a computer asks for do not push each other out.
            db.execute(
                "DELETE FROM flow WHERE rowid IN (SELECT rowid FROM flow \
                 WHERE (verifier LIKE '%:%') = ? ORDER BY rowid DESC LIMIT -1 OFFSET ?)",
                params![exchange.contains(':'), MOST_FLOWS],
            )
        })?;
        Ok(())
    }

    /// What `begin` was told, left as it is. It names the table a sign-in needs, as `session` does.
    pub fn peek(&self, state: &str) -> anyhow::Result<Option<String>> {
        self.db.read(|db| {
            db.query_row(
                "SELECT f.verifier FROM flow f LEFT JOIN session_cookie c ON c.token = f.state \
                 WHERE f.state = ? AND f.expires > ?",
                params![hashed(state), now()],
                |row| row.get(0),
            )
            .optional()
        })
    }

    /// What `begin` was told, once.
    pub fn take(&self, state: &str) -> anyhow::Result<Option<String>> {
        self.db.change(|db| {
            db.query_row(
                "DELETE FROM flow WHERE state = ? AND expires > ? RETURNING verifier",
                params![hashed(state), now()],
                |row| row.get(0),
            )
            .optional()
        })
    }

    /// Opens a session for someone who is on the access list, and returns its token.
    pub fn grant(&self, user: &Verified) -> anyhow::Result<Option<String>> {
        let (token, now) = (token()?, now());
        let (key, provider) = (hashed(&user.email), provider_of(&user.principal));
        let opened = self.db.change(|db| {
            db.execute("DELETE FROM email_session WHERE expires <= ?", [now])?;
            if provider == "discord" {
                remember_discord_email(db, &user.principal, &key)?;
            }
            db.execute(
                "INSERT OR IGNORE INTO email_account \
                 (email, provider, principal, profile, name, avatar, joined_at, last_seen_at, \
                 last_activity_at, last_activity) \
                 SELECT email, ?1, ?2, ?3, ?4, ?5, ?6, ?6, ?6, 'Signed in' FROM email_access \
                 WHERE email = ?7 AND (email IN (SELECT email FROM approved_email) OR \
                 ?2 IN (SELECT principal FROM discord_access))",
                params![
                    provider,
                    user.principal,
                    profile_of(&user.principal),
                    user.name,
                    user.avatar,
                    now,
                    key
                ],
            )?;
            let opened = db.execute(
                &format!(
                    "INSERT INTO email_session SELECT ?, a.principal, ? FROM email_account a \
                     {ACTIVE_PROFILE} WHERE a.principal = ? AND a.email = ?"
                ),
                params![hashed(&token), now + IDLE_SECONDS, user.principal, key],
            )?;
            if opened == 0 {
                return Ok(false);
            }
            db.execute(
                "INSERT INTO session_cookie VALUES (?, ?)",
                params![hashed(&token), now + COOKIE_SECONDS],
            )?;
            db.execute(
                "UPDATE email_account SET name = ?1, avatar = ?2, \
                 joined_at = CASE WHEN joined_at = 0 THEN ?3 ELSE joined_at END, \
                 last_seen_at = ?3, \
                 last_activity_at = CASE WHEN last_activity_at = 0 THEN ?3 \
                 ELSE last_activity_at END, \
                 last_activity = CASE WHEN last_activity = '' THEN 'Signed in' \
                 ELSE last_activity END WHERE principal = ?4",
                params![user.name, user.avatar, now, user.principal],
            )?;
            // One too many ends the one unused longest.
            db.execute(
                "DELETE FROM email_session WHERE rowid IN (SELECT rowid FROM email_session \
                 WHERE principal = ? ORDER BY expires DESC, rowid DESC LIMIT -1 OFFSET ?)",
                params![user.principal, MOST_SESSIONS],
            )?;
            Ok(true)
        })?;
        Ok(opened.then_some(token))
    }

    /// Adds another provider's sign-in to the account of a session that is still approved.
    pub fn link(&self, session: &str, user: &Verified) -> anyhow::Result<bool> {
        let (key, provider, now) = (hashed(&user.email), provider_of(&user.principal), now());
        self.db.change(|db| {
            let profile: Option<String> = db
                .query_row(
                    &format!(
                        "SELECT a.profile FROM email_session s \
                         JOIN email_account a ON a.principal = s.principal {ACTIVE_PROFILE} \
                         WHERE s.token = ?1 AND s.expires > ?2 AND a.provider <> ?3 \
                         AND NOT EXISTS (SELECT 1 FROM email_account other \
                         WHERE other.profile = a.profile AND other.provider = ?3)"
                    ),
                    params![session, now, provider],
                    |row| row.get(0),
                )
                .optional()?;
            let Some(profile) = profile else {
                return Ok(false);
            };
            // A login that already shares a profile cannot take that profile to another one.
            let paired = db
                .prepare(
                    "SELECT 1 FROM email_account a \
                     JOIN email_account other ON other.profile = a.profile \
                     WHERE a.principal = ? AND other.principal <> a.principal",
                )?
                .exists([&user.principal])?;
            if paired {
                return Ok(false);
            }
            db.execute(
                "INSERT OR IGNORE INTO email_access (email, permitted, owner, invited_at) \
                 VALUES (?, 0, 0, 0)",
                [&key],
            )?;
            let linked = db.execute(
                "INSERT OR IGNORE INTO email_account \
                 (email, provider, principal, profile, name, avatar, joined_at, last_seen_at, \
                 last_activity_at, last_activity) \
                 VALUES (?1, ?2, ?3, ?4, ?5, ?6, ?7, ?7, ?7, 'Linked account') \
                 ON CONFLICT(email, provider) DO UPDATE \
                 SET profile = excluded.profile, name = excluded.name, avatar = excluded.avatar, \
                 joined_at = CASE WHEN email_account.joined_at = 0 \
                 THEN excluded.joined_at ELSE email_account.joined_at END, \
                 last_seen_at = excluded.last_seen_at \
                 WHERE email_account.principal = excluded.principal",
                params![
                    key,
                    provider,
                    user.principal,
                    profile,
                    user.name,
                    user.avatar,
                    now
                ],
            )?;
            if linked > 0 {
                db.execute(
                    "DELETE FROM email_session WHERE principal = ?",
                    [&user.principal],
                )?;
            }
            Ok(linked > 0)
        })
    }

    /// Everyone approved, once however many approvals and sign-ins they have, the owner first.
    pub fn listed(&self) -> anyhow::Result<Vec<Listed>> {
        let people = self.db.read(people)?;
        let mut listed: Vec<_> = people
            .into_iter()
            .map(|person| {
                let entry = person.entry();
                let listed = Listed {
                    profiles: person.profiles.into_iter().collect(),
                    entry,
                };
                (rank(&listed.entry), listed)
            })
            .collect();
        listed.sort_by(|(one, _), (other, _)| one.cmp(other));
        Ok(listed.into_iter().map(|(_, listed)| listed).collect())
    }

    /// The ID on the access list of what was typed: the hash of an email, or a Discord ID.
    fn named(&self, provider: &str, typed: &str) -> Option<String> {
        let typed = strip(typed);
        match provider {
            "google" => self.patterns.email(typed).map(|email| hashed(&email)),
            "discord" => self.patterns.is_discord(typed).then(|| typed.to_owned()),
            _ => None,
        }
    }

    /// The profiles of the person behind an approval, none when nobody approved is named, or `None`
    /// when what was typed is no account of that provider.
    pub fn profiles_of(&self, provider: &str, typed: &str) -> anyhow::Result<Option<Vec<String>>> {
        let Some(id) = self.named(provider, typed) else {
            return Ok(None);
        };
        let person = self
            .db
            .read(|db| Ok(behind(people(db)?, provider, &id)))?
            .unwrap_or_default();
        Ok(Some(person.profiles.into_iter().collect()))
    }

    /// Approves an account, `as_owner` or as it was. Returns its ID on the list and whether it was
    /// there before, or `None` when what was typed is no account of that provider.
    pub fn approve(
        &self,
        provider: &str,
        typed: &str,
        as_owner: bool,
    ) -> anyhow::Result<Option<(String, bool)>> {
        let Some(id) = self.named(provider, typed) else {
            return Ok(None);
        };
        let (known, statement) = if provider == "google" {
            (
                "SELECT 1 FROM email_access WHERE email = ? AND permitted = 1",
                "INSERT INTO email_access (email, permitted, owner, invited_at) \
                 VALUES (?, 1, ?, ?) \
                 ON CONFLICT(email) DO UPDATE SET permitted = 1, \
                 owner = MAX(owner, excluded.owner), \
                 invited_at = CASE WHEN email_access.permitted = 0 \
                 OR email_access.invited_at = 0 \
                 THEN excluded.invited_at ELSE email_access.invited_at END",
            )
        } else {
            (
                "SELECT 1 FROM discord_access WHERE principal = ?",
                "INSERT INTO discord_access (principal, owner, invited_at) VALUES (?, ?, ?) \
                 ON CONFLICT(principal) DO UPDATE SET owner = MAX(owner, excluded.owner), \
                 invited_at = CASE WHEN discord_access.invited_at = 0 \
                 THEN excluded.invited_at ELSE discord_access.invited_at END",
            )
        };
        let already = self.db.change(|db| {
            let already = db.prepare(known)?.exists([&id])?;
            db.execute(statement, params![id, as_owner, now()])?;
            Ok(already)
        })?;
        Ok(Some((id, already)))
    }

    /// Takes back one approval, an owner's too, and ends the sessions of the profiles it let in. What
    /// else was approved of that person stays. False when what was typed is no account.
    ///
    /// Only the command on the server does this. The page takes back a person (`revoke`).
    pub fn withdraw(&self, provider: &str, typed: &str) -> anyhow::Result<bool> {
        let Some(id) = self.named(provider, typed) else {
            return Ok(false);
        };
        self.db.change(|db| {
            let email = match provider {
                "google" => Some(id.clone()),
                _ => email_of(db, &id)?,
            };
            take_back(db, provider, &id)?;
            match email {
                Some(email) => end_sessions(db, &email),
                None => Ok(()),
            }
        })?;
        Ok(true)
    }

    /// Takes back every approval of the person behind one of them, and ends their sessions.
    /// Returns their profiles. An owner stays, and so does the one who asks.
    pub fn revoke(
        &self,
        provider: &str,
        target: &str,
        asking: &str,
    ) -> anyhow::Result<Result<Vec<String>, Kept>> {
        let target = strip(target);
        let id = if provider == "google" && is_hash(target) {
            Some(target.to_owned())
        } else {
            self.named(provider, target)
        };
        let missing = if provider == "google" {
            TEXTS.at("revoke_no_google").words()
        } else {
            TEXTS.at("revoke_no_discord").words()
        };
        let Some(id) = id else {
            return Ok(Err(Kept::Invalid));
        };
        self.db.change(|db| {
            let Some(person) = behind(people(db)?, provider, &id) else {
                return Ok(Err(Kept::Missing(missing)));
            };
            if person.owner {
                let words = TEXTS.at("revoke_owner").words();
                return Ok(Err(Kept::Forbidden(words)));
            }
            if person.profiles.contains(asking) {
                let words = TEXTS.at("revoke_self").words();
                return Ok(Err(Kept::Forbidden(words)));
            }
            for approval in &person.approvals {
                take_back(db, approval.provider, &approval.id)?;
            }
            for profile in &person.profiles {
                db.execute(
                    "DELETE FROM email_session WHERE principal IN \
                     (SELECT principal FROM email_account WHERE profile = ?)",
                    [profile],
                )?;
            }
            Ok(Ok(person.profiles.into_iter().collect()))
        })
    }
}

fn is_hash(words: &str) -> bool {
    words.len() == 64
        && words
            .bytes()
            .all(|byte| matches!(byte, b'0'..=b'9' | b'a'..=b'f'))
}

/// The person whom one approval lets in.
fn behind(people: Vec<Person>, provider: &str, id: &str) -> Option<Person> {
    people.into_iter().find(|person| {
        let mut approvals = person.approvals.iter();
        approvals.any(|approval| approval.provider == provider && approval.id == id)
    })
}

/// Takes one line off the access list.
fn take_back(db: &Transaction<'_>, provider: &str, id: &str) -> rusqlite::Result<()> {
    let statement = if provider == "google" {
        "UPDATE email_access SET permitted = 0, owner = 0 WHERE email = ?"
    } else {
        "DELETE FROM discord_access WHERE principal = ?"
    };
    db.execute(statement, [id])?;
    Ok(())
}

/// Ends the sessions of every profile that has a sign-in with this email.
fn end_sessions(db: &Transaction<'_>, email: &str) -> rusqlite::Result<()> {
    db.execute(
        "DELETE FROM email_session WHERE principal IN \
         (SELECT principal FROM email_account WHERE profile IN \
         (SELECT profile FROM email_account WHERE email = ?))",
        [email],
    )?;
    Ok(())
}

/// The hash of the email with which a Discord login signed in last.
fn email_of(db: &Transaction<'_>, principal: &str) -> rusqlite::Result<Option<String>> {
    db.query_row(
        "SELECT email FROM email_account WHERE principal = ?",
        [principal],
        |row| row.get(0),
    )
    .optional()
}

/// Keeps an approved Discord login with the email it now has. A new email ends the old sessions.
fn remember_discord_email(
    db: &Transaction<'_>,
    principal: &str,
    key: &str,
) -> rusqlite::Result<()> {
    db.execute(
        "INSERT OR IGNORE INTO email_access (email, permitted, owner, invited_at) \
         SELECT ?, 0, 0, 0 FROM discord_access WHERE principal = ?",
        [key, principal],
    )?;
    let previous: Option<String> = db
        .query_row(
            "SELECT a.email FROM email_account a \
             JOIN discord_access d ON d.principal = a.principal \
             WHERE a.principal = ? AND a.email <> ?",
            [principal, key],
            |row| row.get(0),
        )
        .optional()?;
    if let Some(previous) = previous {
        let changed = db.execute(
            "UPDATE OR IGNORE email_account SET email = ? WHERE principal = ?",
            [key, principal],
        )?;
        if changed > 0 {
            end_sessions(db, &previous)?;
            db.execute("DELETE FROM email_session WHERE principal = ?", [principal])?;
        }
    }
    Ok(())
}

fn owners(db: &Transaction<'_>) -> rusqlite::Result<BTreeSet<String>> {
    db.prepare_cached(
        "SELECT DISTINCT p.profile FROM email_account p \
         LEFT JOIN discord_access d ON d.principal = p.principal \
         LEFT JOIN email_access g ON g.email = p.email \
         WHERE d.owner = 1 OR (p.provider = 'google' AND g.permitted = 1 AND g.owner = 1)",
    )?
    .query_map([], |row| row.get(0))?
    .collect()
}

/// One line of the access list: the hash of a Google email, or a Discord ID.
struct Approval {
    provider: &'static str,
    id: String,
    owner: bool,
    invited: i64,
}

/// One sign-in that has used the service.
struct Account {
    email: String,
    provider: String,
    principal: String,
    profile: String,
    name: String,
    avatar: String,
    joined: i64,
    seen: i64,
    active: i64,
    activity: String,
}

/// The approvals and sign-ins that together are one person.
#[derive(Default)]
struct Person {
    approvals: Vec<Approval>,
    profiles: BTreeSet<String>,
    accounts: Vec<Account>,
    owner: bool,
}

/// Every approval with the profiles it lets in, one group a person.
///
/// A Google approval lets in each profile with an account of that email; a Discord approval, each
/// profile with an account of that login's email. Approvals that let in one same profile are one
/// person's, so that taking back one takes back all that could still let them in.
fn people(db: &Transaction<'_>) -> rusqlite::Result<Vec<Person>> {
    let accounts: Vec<Account> = db
        .prepare_cached(
            "SELECT email, provider, principal, profile, name, avatar, joined_at, \
             last_seen_at, last_activity_at, last_activity FROM email_account ORDER BY rowid",
        )?
        .query_map([], |row| {
            Ok(Account {
                email: row.get(0)?,
                provider: row.get(1)?,
                principal: row.get(2)?,
                profile: row.get(3)?,
                name: row.get(4)?,
                avatar: row.get(5)?,
                joined: row.get(6)?,
                seen: row.get(7)?,
                active: row.get(8)?,
                activity: row.get(9)?,
            })
        })?
        .collect::<Result<_, _>>()?;
    let mut approvals: Vec<Approval> = Vec::new();
    for (provider, statement) in [
        (
            "google",
            "SELECT email, owner, invited_at FROM email_access WHERE permitted = 1 \
             ORDER BY rowid",
        ),
        (
            "discord",
            "SELECT principal, owner, invited_at FROM discord_access ORDER BY rowid",
        ),
    ] {
        let mut query = db.prepare_cached(statement)?;
        let rows = query.query_map([], |row| {
            Ok(Approval {
                provider,
                id: row.get(0)?,
                owner: row.get(1)?,
                invited: row.get(2)?,
            })
        })?;
        for approval in rows {
            approvals.push(approval?);
        }
    }
    let email_of: HashMap<&str, &str> = accounts
        .iter()
        .map(|account| (account.principal.as_str(), account.email.as_str()))
        .collect();
    // The number of each approval's group, joined to another's whenever they share a profile.
    let mut group: Vec<usize> = (0..approvals.len()).collect();
    let mut group_of: HashMap<String, usize> = HashMap::new();
    for (at, approval) in approvals.iter().enumerate() {
        let email = match approval.provider {
            "google" => Some(approval.id.as_str()),
            _ => email_of.get(approval.id.as_str()).copied(),
        };
        for account in accounts.iter().filter(|a| Some(a.email.as_str()) == email) {
            let mine = group[at];
            let other = *group_of.entry(account.profile.clone()).or_insert(mine);
            let (keep, drop) = (mine.min(other), mine.max(other));
            for number in group.iter_mut().chain(group_of.values_mut()) {
                if *number == drop {
                    *number = keep;
                }
            }
        }
    }
    let mut people: Vec<Person> = group.iter().map(|_| Person::default()).collect();
    for (approval, number) in approvals.into_iter().zip(group) {
        people[number].approvals.push(approval);
    }
    for account in accounts {
        if let Some(number) = group_of.get(&account.profile) {
            let person = &mut people[*number];
            person.profiles.insert(account.profile.clone());
            person.accounts.push(account);
        }
    }
    people.retain(|person| !person.approvals.is_empty());
    let owners = owners(db)?;
    for person in &mut people {
        person.owner = person.approvals.iter().any(|approval| approval.owner)
            || !person.profiles.is_disjoint(&owners);
        person
            .approvals
            .sort_by_key(|approval| (approval.provider != "google", approval.invited));
    }
    Ok(people)
}

impl Person {
    /// This person as the owner's list shows them.
    fn entry(&self) -> Value {
        // The name and picture are a Google sign-in's first, then the earliest other one's.
        let shown = self.accounts.iter().min_by_key(|account| {
            let joined = if account.joined == 0 {
                i64::MAX
            } else {
                account.joined
            };
            (account.provider != "google", joined)
        });
        let latest = self
            .accounts
            .iter()
            .filter(|account| !account.activity.is_empty())
            .min_by_key(|account| -account.active);
        let known = |time: i64| Some(time).filter(|time| *time != 0);
        let invited = self.approvals.iter().filter_map(|a| known(a.invited));
        let joined = self.accounts.iter().filter_map(|a| known(a.joined));
        let seen = self.accounts.iter().filter_map(|a| known(a.seen));
        let first = &self.approvals[0];
        let approvals = self.approvals.iter();
        json!({
            "provider": first.provider,
            "id": first.id,
            "label": shown.map_or("", |account| &account.name),
            "avatar": shown.map_or("", |account| &account.avatar),
            "owner": self.owner,
            "active": !self.accounts.is_empty(),
            "invited_at": invited.min(),
            "joined_at": joined.min(),
            "last_seen_at": seen.max(),
            "last_activity_at": latest.and_then(|account| known(account.active)),
            "last_activity": latest.map_or("", |account| &account.activity),
            "approvals": approvals
                .map(|a| json!({"provider": a.provider, "id": a.id}))
                .collect::<Vec<_>>(),
            "linked_providers": self
                .accounts
                .iter()
                .map(|account| &account.provider)
                .collect::<BTreeSet<_>>(),
        })
    }
}

/// The owner first, then who signed in, the latest seen first, then by name.
fn rank(entry: &Value) -> (bool, bool, i64, String) {
    let is = |name: &str| entry[name].as_bool().unwrap_or_default();
    let words = |name: &str| entry[name].as_str().unwrap_or_default();
    let label = lower(words("label"));
    let name = if label.is_empty() {
        words("id").to_owned()
    } else {
        label
    };
    let seen = entry["last_seen_at"].as_i64().unwrap_or_default();
    (!is("owner"), !is("active"), -seen, name)
}

/// The names of the browser and the system in a `User-Agent`, each "" when it is not a known one.
fn browser_of(agent: &str) -> (&'static str, &'static str) {
    // The first that is found names it: most of them also claim to be Chrome or Safari.
    const BROWSERS: [(&str, &str); 9] = [
        ("Edg", "Edge"),
        ("OPR/", "Opera"),
        ("Vivaldi/", "Vivaldi"),
        ("SamsungBrowser/", "Samsung Internet"),
        ("Firefox/", "Firefox"),
        ("FxiOS/", "Firefox"),
        ("CriOS/", "Chrome"),
        ("Chrome/", "Chrome"),
        ("Safari/", "Safari"),
    ];
    const SYSTEMS: [(&str, &str); 7] = [
        ("iPhone", "iPhone"),
        ("iPad", "iPad"),
        ("Android", "Android"),
        ("Windows", "Windows"),
        ("CrOS", "ChromeOS"),
        ("Macintosh", "macOS"),
        ("Linux", "Linux"),
    ];
    let first = |known: &[(&str, &'static str)]| {
        let found = known.iter().find(|(mark, _)| agent.contains(mark));
        found.map_or("", |(_, name)| *name)
    };
    (first(&BROWSERS), first(&SYSTEMS))
}

#[cfg(test)]
mod tests {
    use super::*;
    use crate::trials::Kept;

    fn access(kept: &Kept) -> Access {
        let written = json!({"email": ".+", "discord_id": "[0-9]+"});
        let written: crate::words::Written = serde_json::from_value(written).unwrap();
        let access = Access {
            db: kept.db(),
            patterns: written.try_into().unwrap(),
            is_local: false,
        };
        access.prepare().unwrap();
        access
    }

    #[test]
    fn only_so_many_of_each_kind_wait_and_neither_takes_the_others_place() {
        let kept = Kept::new("");
        let access = access(&kept);
        access.begin("a sign-in", "verifier:").unwrap();
        for at in 0..=MOST_FLOWS {
            access.begin(&format!("link {at}"), "account").unwrap();
        }
        let waits = |state: &str| access.peek(state).unwrap().is_some();
        assert!(!waits("link 0"), "the oldest makes room");
        assert!(waits("link 1") && waits(&format!("link {MOST_FLOWS}")));
        assert!(waits("a sign-in"));
        for at in 0..=MOST_FLOWS {
            access.begin(&format!("sign-in {at}"), "verifier:").unwrap();
        }
        assert!(!waits("a sign-in") && !waits("sign-in 0"));
        assert!(waits("sign-in 1") && waits("link 1"));
    }

    #[test]
    fn a_session_stands_when_its_use_cannot_be_noted() {
        let kept = Kept::new("");
        let access = access(&kept);
        let someone = Verified {
            principal: "google:1".to_owned(),
            name: "Someone".to_owned(),
            avatar: String::new(),
            email: "someone@example.com".to_owned(),
        };
        access.approve("google", &someone.email, false).unwrap();
        let session = hashed(&access.grant(&someone).unwrap().unwrap());
        // As on a full disk: what is kept can be read, and nothing can be written.
        let full = "UPDATE email_account SET last_seen_at = 0; \
                    UPDATE session_cookie SET until = 0; \
                    CREATE TRIGGER a BEFORE UPDATE ON email_account \
                    BEGIN SELECT RAISE(ABORT, 'full'); END; \
                    CREATE TRIGGER b BEFORE UPDATE ON session_cookie \
                    BEGIN SELECT RAISE(ABORT, 'full'); END;";
        access.db.change(|db| db.execute_batch(full)).unwrap();
        let found = access.session(&session).unwrap().unwrap();
        assert_eq!(found.principal, someone.principal);
        assert!(!access.cookie_due(&session, "").unwrap(), "it comes later");
        assert!(access.session("another").unwrap().is_none());
        let ends = "UPDATE email_session SET expires = 1";
        access.db.change(|db| db.execute(ends, [])).unwrap();
        assert!(access.session(&session).unwrap().is_none());
    }
}
