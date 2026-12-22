//! Who may see an account's saved artifacts, as `webchat/artifact_store.py` keeps it.

use rusqlite::{OptionalExtension as _, Transaction, params};
use serde_json::{Value, json};

use super::{Db, base64url, clock, random};
use crate::words::strip;
use jarvis_contracts::artifacts::LONGEST_TITLE;

const COLUMNS: &str = "id, path, title, mode, updated_at";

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
    pub path: String,
    pub title: String,
    pub mode: Mode,
    /// Who may see it, each a provider and the address or number there.
    pub list: Vec<(String, String)>,
    updated: f64,
}

impl Share {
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
        path: row.get(1)?,
        title: row.get(2)?,
        // One this version does not know is nobody else's to see.
        mode: Mode::read(&row.get::<_, String>(3)?).unwrap_or(Mode::Private),
        list: Vec::new(),
        updated: row.get(4)?,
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
