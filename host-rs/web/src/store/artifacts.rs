//! Who may see an account's saved artifacts, as `webchat/artifact_store.py` keeps it: how each is
//! shared, and the sessions of visitors who signed in only to see such a page. Those open nothing
//! else, and are kept apart from the accounts.

use jarvis_contracts::artifacts::LONGEST_TITLE;
use rusqlite::{OptionalExtension as _, Transaction, params};
use serde_json::{Value, json};

use super::{Db, access::Verified, base64url, clock, hashed, hex, now, random, sha256, token};
use crate::words::{lower, strip};

/// How long someone stays signed in for shared pages.
pub const VIEWER_SECONDS: i64 = 7 * 86_400;
const COLUMNS: &str = "id, profile, path, title, mode, updated_at";

/// How an artifact is shared.
#[derive(Clone, Copy, Debug, PartialEq)]
pub enum Mode {
    Private,
    Public,
    /// With the people on its list.
    Whitelist,
}

impl Mode {
    const ALL: [(&str, Self); 3] = [
        ("private", Self::Private),
        ("public", Self::Public),
        ("whitelist", Self::Whitelist),
    ];

    pub fn read(name: &str) -> Option<Self> {
        let found = Self::ALL.into_iter().find(|(known, _)| *known == name);
        found.map(|(_, mode)| mode)
    }

    pub fn name(self) -> &'static str {
        Self::ALL[self as usize].0
    }
}

/// How one artifact of an account is shared.
#[derive(Debug)]
pub struct Share {
    pub id: String,
    /// Whose it is.
    pub profile: String,
    pub path: String,
    pub title: String,
    pub mode: Mode,
    /// Who may see it, each a provider and the address or number there.
    pub list: Vec<(String, String)>,
    updated: f64,
}

impl Share {
    /// Whether a file that last changed at `changed` surely is what was approved. Its own time may lag
    /// behind the clock by a moment.
    pub fn is_since(&self, changed: f64) -> bool {
        self.mode == Mode::Private || changed + 1.0 < self.updated
    }

    /// What it is called on its page.
    pub fn name(&self) -> &str {
        match self.title.as_str() {
            "" => self.path.rsplit('/').next().unwrap_or_default(),
            title => title,
        }
    }

    fn is_for(&self, provider: &str, target: &str) -> bool {
        let mut list = self.list.iter();
        !target.is_empty() && list.any(|(known, listed)| known == provider && listed == target)
    }

    /// Whether someone may see it: `account` and `discord` are those of a session at this site, ""
    /// without one, and `viewer` signed in only for such pages.
    pub fn is_open_to(&self, account: &str, discord: &str, viewer: Option<&Viewer>) -> bool {
        if (!account.is_empty() && account == self.profile) || self.mode == Mode::Public {
            return true;
        }
        self.mode == Mode::Whitelist
            && (self.is_for("discord", discord)
                || viewer.is_some_and(|viewer| match viewer.provider.as_str() {
                    "google" => self.is_for("google", &lower(&viewer.email)),
                    _ => self.is_for("discord", &viewer.discord),
                }))
    }

    /// What its owner is told.
    pub fn entry(&self) -> Value {
        let list = self.list.iter();
        let list: Vec<_> = list
            .map(|(provider, target)| json!({"provider": provider, "target": target}))
            .collect();
        let url = match self.mode {
            Mode::Private => String::new(),
            _ => format!("/a/{}", self.id),
        };
        json!({
            "id": self.id,
            "path": self.path,
            "title": self.title,
            "mode": self.mode.name(),
            "share_url": url,
            "whitelist": list,
            "updated_at": self.updated,
        })
    }
}

/// Someone who signed in only to see what is shared with them.
#[derive(Debug)]
pub struct Viewer {
    provider: String,
    email: String,
    discord: String,
    called: String,
}

impl Viewer {
    /// What tells them who they are signed in as.
    pub fn name(&self) -> &str {
        let mut names = [&self.email, &self.discord, &self.called].into_iter();
        names
            .find(|name| !name.is_empty())
            .map_or("", String::as_str)
    }
}

/// A change to how an artifact is shared. What is `None` stays as it is.
pub struct Sharing<'a> {
    pub mode: Mode,
    pub title: Option<&'a str>,
    pub list: Option<&'a [(&'static str, String)]>,
    /// What is kept of the content that may be seen, or "" for none.
    pub digest: &'a str,
}

pub struct Artifacts(pub Db);

fn title(typed: &str) -> String {
    strip(typed).chars().take(LONGEST_TITLE).collect()
}

fn new_id() -> rusqlite::Result<String> {
    let made = random::<18>();
    let made = made.map_err(|error| rusqlite::Error::ToSqlConversionFailure(error.into()))?;
    Ok(base64url(&made))
}

/// The share that `whose` picks, with its two values.
fn found(
    db: &Transaction<'_>,
    whose: &str,
    values: impl rusqlite::Params,
) -> rusqlite::Result<Option<Share>> {
    let share = db
        .prepare_cached(&format!(
            "SELECT {COLUMNS} FROM artifact_share WHERE {whose}"
        ))?
        .query_row(values, share)
        .optional()?;
    share.map(|share| with_list(db, share)).transpose()
}

fn share(row: &rusqlite::Row<'_>) -> rusqlite::Result<Share> {
    Ok(Share {
        id: row.get(0)?,
        profile: row.get(1)?,
        path: row.get(2)?,
        title: row.get(3)?,
        // One this version does not know is nobody else's to see.
        mode: Mode::read(&row.get::<_, String>(4)?).unwrap_or(Mode::Private),
        list: Vec::new(),
        updated: row.get(5)?,
    })
}

fn with_list(db: &Transaction<'_>, mut share: Share) -> rusqlite::Result<Share> {
    share.list = db
        .prepare_cached(
            "SELECT provider, target FROM artifact_whitelist WHERE artifact_id = ? \
             ORDER BY provider, target",
        )?
        .query_map([&share.id], |row| Ok((row.get(0)?, row.get(1)?)))?
        .collect::<Result<_, _>>()?;
    Ok(share)
}

fn of_path(db: &Transaction<'_>, profile: &str, path: &str) -> rusqlite::Result<Option<Share>> {
    found(db, "profile = ? AND path = ?", [profile, path])
}

fn add(
    db: &Transaction<'_>,
    profile: &str,
    path: &str,
    title: &str,
    mode: Mode,
    now: f64,
) -> rusqlite::Result<String> {
    let id = new_id()?;
    db.execute(
        "INSERT INTO artifact_share (id, profile, path, title, mode, created_at, updated_at) \
         VALUES (?1, ?2, ?3, ?4, ?5, ?6, ?6)",
        params![id, profile, path, title, mode.name(), now],
    )?;
    Ok(id)
}

fn ensured(
    db: &Transaction<'_>,
    profile: &str,
    path: &str,
    title: &str,
) -> rusqlite::Result<Share> {
    if let Some(share) = of_path(db, profile, path)? {
        return Ok(share);
    }
    add(db, profile, path, title, Mode::Private, clock())?;
    of_path(db, profile, path)?.ok_or(rusqlite::Error::QueryReturnedNoRows)
}

impl Artifacts {
    /// How each of these artifacts of an account is shared, in their order. One nobody shared yet
    /// is private from now on.
    pub fn of_paths(&self, profile: &str, paths: &[&str]) -> anyhow::Result<Vec<Share>> {
        let known = self.0.read(|db| {
            let shares = paths.iter().map(|path| of_path(db, profile, path));
            shares.collect::<rusqlite::Result<Option<Vec<_>>>>()
        })?;
        if let Some(known) = known {
            return Ok(known);
        }
        self.0.change(|db| {
            let shares = paths.iter().map(|path| ensured(db, profile, path, ""));
            shares.collect()
        })
    }

    /// Begins anew for a file that was just made: whoever could see the one before cannot see it.
    pub fn renew(&self, profile: &str, path: &str, typed: &str) -> anyhow::Result<Share> {
        self.0.change(|db| {
            delete(db, profile, path)?;
            ensured(db, profile, path, &title(typed))
        })
    }

    pub fn share(&self, profile: &str, path: &str, to: &Sharing<'_>) -> anyhow::Result<Share> {
        let named = to.title.map(title);
        self.0.change(|db| {
            let now = clock();
            let id = if let Some(share) = of_path(db, profile, path)? {
                let title = named.as_deref().unwrap_or(&share.title);
                db.execute(
                    "UPDATE artifact_share SET mode = ?, title = ?, updated_at = ? WHERE id = ?",
                    params![to.mode.name(), title, now, share.id],
                )?;
                share.id
            } else {
                let title = named.as_deref().unwrap_or_default();
                add(db, profile, path, title, to.mode, now)?
            };
            db.execute(
                "INSERT OR REPLACE INTO artifact_content (artifact_id, digest) VALUES (?, ?)",
                [&id, to.digest],
            )?;
            if let Some(list) = to.list {
                db.execute(
                    "DELETE FROM artifact_whitelist WHERE artifact_id = ?",
                    [&id],
                )?;
                for (provider, target) in list {
                    db.execute(
                        "INSERT OR IGNORE INTO artifact_whitelist \
                         (artifact_id, provider, target, added_at) VALUES (?, ?, ?, ?)",
                        params![id, provider, target, now],
                    )?;
                }
            }
            of_path(db, profile, path)?.ok_or(rusqlite::Error::QueryReturnedNoRows)
        })
    }

    /// Since when only reports that our code builds are shown as pages. The Python server keeps it
    /// when a version that builds them first opens the file.
    pub fn since(&self) -> anyhow::Result<f64> {
        let since = self.0.read(|db| {
            db.query_row("SELECT min(at) FROM built_since", [], |row| {
                row.get::<_, Option<f64>>(0)
            })
        })?;
        Ok(since.unwrap_or_default())
    }

    /// The artifact with this public ID.
    pub fn by_id(&self, id: &str) -> anyhow::Result<Option<Share>> {
        let is_plain = |byte: u8| byte.is_ascii_alphanumeric() || b"-_".contains(&byte);
        if !(16..=48).contains(&id.len()) || !id.bytes().all(is_plain) {
            return Ok(None);
        }
        self.0.read(|db| found(db, "id = ?", [id]))
    }

    /// Whether `content` is what was approved when it was shared this way: a file that took the
    /// place of that one is not.
    pub fn is_approved(&self, share: &Share, content: &[u8]) -> anyhow::Result<bool> {
        let digest = self.0.read(|db| {
            db.prepare_cached(
                "SELECT digest FROM artifact_content JOIN artifact_share ON artifact_id = id \
                 WHERE id = ? AND mode = ? AND updated_at = ?",
            )?
            .query_row(params![share.id, share.mode.name(), share.updated], |row| {
                row.get::<_, String>(0)
            })
            .optional()
        })?;
        Ok(digest.is_some_and(|digest| digest == hex(&sha256(content))))
    }

    /// Signs someone in for shared pages alone, and returns the token of their cookie.
    pub fn grant(&self, user: &Verified) -> anyhow::Result<String> {
        const LONGEST_NAME: usize = 120;
        let token = token()?;
        let (provider, email, discord) = if user.principal.starts_with("google:") {
            ("google", lower(strip(&user.email)), "")
        } else {
            let id = user.principal.strip_prefix("discord:");
            (
                "discord",
                String::new(),
                strip(id.unwrap_or(&user.principal)),
            )
        };
        let name: String = user.name.chars().take(LONGEST_NAME).collect();
        self.0.change(|db| {
            db.execute("DELETE FROM viewer_session WHERE expires <= ?", [now()])?;
            db.execute(
                "INSERT INTO viewer_session \
                 (token_hash, provider, email, discord_id, name, expires) VALUES (?, ?, ?, ?, ?, ?)",
                params![hashed(&token), provider, email, discord, name, now() + VIEWER_SECONDS],
            )?;
            Ok(())
        })?;
        Ok(token)
    }

    /// Who a cookie for shared pages belongs to.
    pub fn viewer(&self, token: &str) -> anyhow::Result<Option<Viewer>> {
        if token.is_empty() {
            return Ok(None);
        }
        self.0.read(|db| {
            db.prepare_cached(
                "SELECT provider, email, discord_id, name FROM viewer_session \
                 WHERE token_hash = ? AND expires > ?",
            )?
            .query_row(params![hashed(token), now()], |row| {
                Ok(Viewer {
                    provider: row.get(0)?,
                    email: row.get(1)?,
                    discord: row.get(2)?,
                    called: row.get(3)?,
                })
            })
            .optional()
        })
    }

    pub fn close_viewer(&self, token: &str) -> anyhow::Result<()> {
        if token.is_empty() {
            return Ok(());
        }
        self.0.change(|db| {
            db.execute(
                "DELETE FROM viewer_session WHERE token_hash = ?",
                [hashed(token)],
            )
        })?;
        Ok(())
    }

    /// Forgets how an artifact was shared.
    pub fn remove(&self, profile: &str, path: &str) -> anyhow::Result<()> {
        self.0.change(|db| delete(db, profile, path))
    }
}

fn delete(db: &Transaction<'_>, profile: &str, path: &str) -> rusqlite::Result<()> {
    db.execute(
        "DELETE FROM artifact_share WHERE profile = ? AND path = ?",
        [profile, path],
    )?;
    Ok(())
}
