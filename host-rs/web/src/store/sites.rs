//! The sites accounts host, each with its releases and how often it was opened.
//!
//! The rules are those of `webchat/site_store.py`. Everything that can be refused is looked at before
//! the first change, so a refusal leaves the file as it was.

use std::{
    collections::HashMap,
    sync::{Arc, Mutex, PoisonError, Weak},
};

use jarvis_contracts::Json;
use rusqlite::{OptionalExtension as _, Row, Transaction, params};

use super::{Db, clock, now};

/// What people are told about their sites.
pub const TEXTS: Json = jarvis_contracts::TEXTS.at("sites");
pub const HOURS: f64 = jarvis_contracts::LIMITS
    .at("site")
    .at("hours_default")
    .number();
const HOUR: f64 = 3600.0;
const DAY: i64 = 86_400;
/// What Python calls 1 January 1970, counted from the first day of year 1.
const FIRST_DAY: i64 = 719_163;
const PAGE: &str = "index.html";
const SELECT: &str = "SELECT site.site_id, profile, rel, title, visibility, created, expires, \
     coalesce(head.version, 0), coalesce(head.previous, 0), coalesce(head.revision, 0), \
     coalesce(head.updated, 0) FROM site LEFT JOIN head USING(site_id)";

/// One hosted folder and who may open it.
#[derive(Clone, Debug)]
pub struct Site {
    pub id: String,
    pub profile: String,
    /// The folder in the account's workspace.
    pub folder: String,
    pub title: String,
    pub visibility: String,
    pub created: f64,
    /// When it goes offline; 0 is never.
    pub expires: f64,
    /// The release that is shown, and the one before it; 0 is none.
    pub version: i64,
    pub previous: i64,
    /// Counts every change.
    pub revision: i64,
    /// When a release was last put online. `None` before the first change.
    pub updated: Option<f64>,
}

impl Site {
    fn read(row: &Row<'_>) -> rusqlite::Result<Self> {
        Ok(Self {
            id: row.get(0)?,
            profile: row.get(1)?,
            folder: row.get(2)?,
            title: row.get(3)?,
            visibility: row.get(4)?,
            created: row.get(5)?,
            expires: row.get(6)?,
            version: row.get(7)?,
            previous: row.get(8)?,
            revision: row.get(9)?,
            updated: match row.get(10)? {
                rusqlite::types::Value::Real(at) => Some(at),
                _ => None,
            },
        })
    }

    pub fn is_public(&self) -> bool {
        self.visibility == "public"
    }

    pub fn has_expired(&self) -> bool {
        self.expires > 0.0 && clock() >= self.expires
    }
}

/// What to do with the releases of a site.
#[derive(Clone, Copy, Debug, PartialEq)]
pub enum Action {
    Edit,
    Rollback,
    Resume,
}

/// A change to a site that was read at `revision`.
pub struct Change<'a> {
    pub revision: i64,
    pub action: Action,
    pub title: &'a str,
    pub visibility: &'a str,
    /// For how long it stays online from now.
    pub hours: Option<f64>,
}

/// Whether a page can be shown to the people it is for.
#[derive(Clone, Copy)]
pub struct Showing {
    /// The bytes the account may still send this hour. Without it there is no limit.
    pub left: Option<i64>,
    /// Whether what the account shares is shown at all.
    pub is_shown: bool,
}

/// Why a site was not changed.
#[derive(Debug, PartialEq)]
pub enum Refused {
    Conflict(&'static str),
    Invalid(&'static str),
    TooMuch(&'static str),
}

/// Which file of a site at which revision: every change makes a new one, also of what is private now.
type Place = (String, i64, String);

pub struct Sites {
    pub db: Db,
    /// What is being sent. Everyone who opens a file shares one copy of it, so a visitor who asks many
    /// times and takes nothing costs no more than one who asks once.
    sent: Mutex<HashMap<Place, Weak<Vec<u8>>>>,
}

impl Sites {
    pub fn new(db: Db) -> Self {
        Self {
            db,
            sent: Mutex::default(),
        }
    }

    /// The account's sites, oldest first, each with how often it was opened today.
    pub fn of(&self, profile: &str) -> anyhow::Result<Vec<(Site, i64)>> {
        self.db.read(|db| {
            let mut found = Vec::new();
            let mut sites =
                db.prepare_cached(&format!("{SELECT} WHERE profile = ? ORDER BY created"))?;
            let mut rows = sites.query([profile])?;
            while let Some(row) = rows.next()? {
                let site = Site::read(row)?;
                let views = views(db, &site.id)?;
                found.push((site, views));
            }
            Ok(found)
        })
    }

    pub fn get(&self, id: &str) -> anyhow::Result<Option<Site>> {
        self.db.read(|db| get(db, id))
    }

    /// Changes a site and returns it, with how often it was opened today.
    pub fn change(
        &self,
        id: &str,
        change: &Change<'_>,
        showing: Showing,
    ) -> anyhow::Result<Result<(Site, i64), Refused>> {
        self.db.change(|db| {
            let Some(site) = get(db, id)? else {
                return Ok(Err(Refused::Invalid(TEXTS.at("missing").words())));
            };
            let next = match next(db, &site, change, showing)? {
                Ok(next) => next,
                Err(refused) => return Ok(Err(refused)),
            };
            db.execute(
                "UPDATE site SET title = ?, visibility = ?, expires = ? WHERE site_id = ?",
                params![change.title, change.visibility, next.expires, id],
            )?;
            db.execute(
                "INSERT OR REPLACE INTO head (site_id, version, previous, revision, updated) \
                 VALUES (?, ?, ?, ?, ?)",
                params![
                    id,
                    next.version,
                    next.previous,
                    next.revision,
                    next.updated.unwrap_or_default()
                ],
            )?;
            Ok(Ok((next, views(db, id)?)))
        })
    }

    /// Forgets a site with its releases and how often it was opened.
    pub fn delete(&self, id: &str, revision: i64) -> anyhow::Result<Result<(), Refused>> {
        self.db.change(|db| {
            if get(db, id)?.is_none_or(|site| site.revision != revision) {
                let words = TEXTS.at("changed_stop").words();
                return Ok(Err(Refused::Conflict(words)));
            }
            db.execute("DELETE FROM site WHERE site_id = ?", [id])?;
            Ok(Ok(()))
        })
    }

    /// Counts that someone opened a page of it today.
    pub fn opened(&self, id: &str) -> anyhow::Result<()> {
        self.db.change(|db| {
            db.execute(
                "INSERT INTO site_view (site_id, day, views) \
                 SELECT site_id, ?, 1 FROM site WHERE site_id = ? \
                 ON CONFLICT(site_id, day) DO UPDATE SET views = views + 1",
                params![today(), id],
            )?;
            Ok(())
        })
    }

    /// A file of the release that is shown, unless the site changed since it was read.
    pub fn file(&self, site: &Site, path: &str) -> anyhow::Result<Option<Arc<Vec<u8>>>> {
        const OF: &str = "FROM asset JOIN head USING(site_id, version) \
             WHERE site_id = ? AND revision = ? AND path = ?";
        self.db.read(|db| {
            let asked = (site.id.as_str(), site.revision, path);
            let is_there = db
                .prepare_cached(&format!("SELECT 1 {OF}"))?
                .exists(asked)?;
            if !is_there {
                return Ok(None);
            }
            // Held while reading, so that many who come at once wait for one copy.
            let mut sent = self.sent.lock().unwrap_or_else(PoisonError::into_inner);
            let place = (site.id.clone(), site.revision, path.to_owned());
            if let Some(content) = sent.get(&place).and_then(Weak::upgrade) {
                return Ok(Some(content));
            }
            let content: Vec<u8> = db
                .prepare_cached(&format!("SELECT data {OF}"))?
                .query_row(asked, |row| row.get(0))?;
            let content = Arc::new(content);
            sent.retain(|_, content| content.strong_count() > 0);
            sent.insert(place, Arc::downgrade(&content));
            Ok(Some(content))
        })
    }
}

/// A site as `change` leaves it, when it may.
fn next(
    db: &Transaction<'_>,
    site: &Site,
    change: &Change<'_>,
    showing: Showing,
) -> rusqlite::Result<Result<Site, Refused>> {
    let invalid = |name| Ok(Err(Refused::Invalid(TEXTS.at(name).words())));
    let (resumes, rolls_back) = (
        change.action == Action::Resume,
        change.action == Action::Rollback,
    );
    if site.revision != change.revision {
        return Ok(Err(Refused::Conflict(TEXTS.at("changed").words())));
    }
    if resumes && site.version == 0 {
        return invalid("nothing_to_resume");
    }
    let mut next = Site {
        title: change.title.to_owned(),
        visibility: change.visibility.to_owned(),
        revision: site.revision + 1,
        updated: Some(site.updated.unwrap_or_default()),
        ..site.clone()
    };
    // Another release keeps the time already chosen. An expired site gets the default time.
    if resumes || change.hours.is_some() || (rolls_back && site.expires <= clock()) {
        next.expires = clock() + change.hours.unwrap_or(HOURS) * HOUR;
    }
    if rolls_back {
        if site.previous == 0 {
            return invalid("no_earlier");
        }
        (next.version, next.previous) = (site.previous, site.version);
        next.updated = Some(clock());
    }
    if next.version == 0 {
        return Ok(Ok(next));
    }
    let page: Option<i64> = db
        .prepare_cached(
            "SELECT length(data) FROM asset WHERE site_id = ? AND version = ? AND path = ?",
        )?
        .query_row(params![next.id, next.version, PAGE], |row| row.get(0))
        .optional()?;
    let Some(page) = page.filter(|page| *page > 0) else {
        return invalid("unverified");
    };
    let is_published = !site.is_public() && next.is_public();
    if resumes || rolls_back || is_published {
        if showing.left.is_some_and(|left| left < page) {
            return Ok(Err(Refused::TooMuch(TEXTS.at("transfer").words())));
        }
        if !showing.is_shown || next.has_expired() {
            return invalid("not_shown");
        }
    }
    Ok(Ok(next))
}

fn get(db: &Transaction<'_>, id: &str) -> rusqlite::Result<Option<Site>> {
    db.prepare_cached(&format!("{SELECT} WHERE site.site_id = ?"))?
        .query_row([id], Site::read)
        .optional()
}

fn views(db: &Transaction<'_>, id: &str) -> rusqlite::Result<i64> {
    let views = db
        .prepare_cached("SELECT views FROM site_view WHERE site_id = ? AND day = ?")?
        .query_row(params![id, today()], |row| row.get(0))
        .optional()?;
    Ok(views.unwrap_or_default())
}

/// Today in UTC, as Python counts days.
fn today() -> i64 {
    now().div_euclid(DAY) + FIRST_DAY
}
