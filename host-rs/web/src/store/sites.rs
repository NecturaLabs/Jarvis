//! The sites accounts host, each with its releases and how often it was opened.
//!
//! The rules are those of `webchat/site_store.py`. A change is one transaction: a release is there whole or
//! not at all, and until then visitors get the one before it.

use std::{
    borrow::Cow,
    collections::HashMap,
    sync::{Arc, Mutex, PoisonError, Weak},
};

use jarvis_contracts::Json;
use rusqlite::{OptionalExtension as _, Row, Transaction, params};
use serde_json::Value;

use super::{Db, base64url, clock, now, random};
use crate::release::{Files, PAGE};

/// What people are told about their sites.
pub const TEXTS: Json = jarvis_contracts::TEXTS.at("sites");
pub const HOURS: f64 = jarvis_contracts::LIMITS
    .at("site")
    .at("hours_default")
    .number();
const HOUR: f64 = 3600.0;
const DAY: i64 = 86_400;
/// How long is kept what a request began with.
const KEEPS_TURNS: f64 = 7.0 * 24.0 * HOUR;
/// What Python calls 1 January 1970, counted from the first day of year 1.
const FIRST_DAY: i64 = 719_163;
/// What the releases of one account may take together.
const LARGEST: i64 = jarvis_contracts::LIMITS
    .at("site")
    .at("account_bytes")
    .whole() as i64;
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
#[derive(Clone, Copy)]
pub enum Action<'a> {
    Edit,
    Rollback,
    Resume,
    Release(&'a Files),
}

/// A change to a site that was read at `revision`.
pub struct Change<'a> {
    pub revision: i64,
    pub action: Action<'a>,
    pub title: &'a str,
    pub visibility: &'a str,
    /// For how long it stays online from now.
    pub hours: Option<f64>,
}

/// A site for a folder that has none.
pub struct New<'a> {
    pub profile: &'a str,
    pub folder: &'a str,
    pub title: &'a str,
    pub visibility: &'a str,
    pub hours: f64,
    /// Whether one that is there already is refused, though it is the same.
    pub is_first: bool,
}

/// Whoever wants a change, asked while nobody else can change the file.
pub struct Asks<'a> {
    /// `None` when they may no longer have it.
    pub showing: &'a dyn Fn() -> anyhow::Result<Option<Showing>>,
    /// Whether they stopped it, asked last of all.
    pub is_stopped: &'a dyn Fn() -> bool,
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
    Conflict(Cow<'static, str>),
    Invalid(&'static str),
    TooMuch(&'static str),
    /// Whoever asks may no longer have it, and is told why by whoever let them in.
    Unwelcome,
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

    /// Makes a site with its first release, and returns it with how often it was opened today. A folder
    /// that has the same site already keeps it as it is.
    pub fn create(&self, new: &New<'_>, files: &Files, asks: &Asks<'_>) -> Done {
        let id = base64url(&random::<24>()?);
        self.db.change_unless(|db| {
            let there = db
                .prepare_cached(&format!("{SELECT} WHERE profile = ? AND rel = ?"))?
                .query_row([new.profile, new.folder], Site::read)
                .optional()?;
            if let Some(site) = there {
                if new.is_first || site.visibility != new.visibility || site.title != new.title {
                    let words = TEXTS.at("taken").words();
                    let words = words.replace("{visibility}", &site.visibility);
                    return Ok(Err(Refused::Conflict(words.into())));
                }
                let views = views(db, &site.id)?;
                return Ok(Ok((site, views)));
            }
            let created = clock();
            let site = Site {
                id,
                profile: new.profile.to_owned(),
                folder: new.folder.to_owned(),
                title: new.title.to_owned(),
                visibility: new.visibility.to_owned(),
                created,
                expires: created + new.hours * HOUR,
                version: 0,
                previous: 0,
                revision: 0,
                updated: None,
            };
            db.execute(
                "INSERT INTO site (site_id, profile, rel, title, visibility, created, expires) \
                 VALUES (?, ?, ?, ?, ?, ?, ?)",
                params![
                    site.id,
                    site.profile,
                    site.folder,
                    site.title,
                    site.visibility,
                    site.created,
                    site.expires
                ],
            )?;
            let change = Change {
                revision: 0,
                action: Action::Release(files),
                title: new.title,
                visibility: new.visibility,
                hours: None,
            };
            make(db, &site, &change, asks)
        })
    }

    /// Changes a site and returns it, with how often it was opened today.
    pub fn change(&self, id: &str, change: &Change<'_>, asks: &Asks<'_>) -> Done {
        self.db.change_unless(|db| {
            let Some(site) = get(db, id)? else {
                return Ok(Err(Refused::Invalid(TEXTS.at("missing").words())));
            };
            make(db, &site, change, asks)
        })
    }

    /// Forgets a site with its releases and how often it was opened.
    pub fn delete(
        &self,
        id: &str,
        revision: i64,
        is_stopped: &dyn Fn() -> bool,
    ) -> anyhow::Result<Result<(), Refused>> {
        self.db.change_unless(|db| {
            if get(db, id)?.is_none_or(|site| site.revision != revision) {
                let words = TEXTS.at("changed_stop").words();
                return Ok(Err(Refused::Conflict(words.into())));
            }
            db.execute("DELETE FROM site WHERE site_id = ?", [id])?;
            if is_stopped() {
                return Ok(Err(Refused::Conflict(TEXTS.at("cancelled").words().into())));
            }
            Ok(Ok(()))
        })
    }

    /// Keeps the sites that a request begins with, and returns those that it began with first.
    pub fn keep(&self, profile: &str, request: &str, sites: &Value) -> anyhow::Result<Value> {
        self.db.change(|db| {
            forget(db)?;
            db.execute(
                "INSERT OR IGNORE INTO site_turn (profile, run, started, snapshot, claimed) \
                 VALUES (?, ?, ?, ?, 0)",
                params![profile, request, clock(), sites.to_string()],
            )?;
            Ok(begun(db, profile, request)?.0)
        })
    }

    /// The sites that a request began with, and whether it claimed the change of one. None are left of a
    /// request that nobody kept.
    pub fn kept(&self, profile: &str, request: &str) -> anyhow::Result<(Value, bool)> {
        self.db.change(|db| {
            forget(db)?;
            begun(db, profile, request)
        })
    }

    /// Whether a request may change a site: once, and only if it is known what it began with.
    pub fn claim(&self, profile: &str, request: &str) -> anyhow::Result<bool> {
        const CLAIM: &str =
            "UPDATE site_turn SET claimed = 1 WHERE profile = ? AND run = ? AND claimed = 0";
        let claimed = self.db.change(|db| db.execute(CLAIM, [profile, request]))?;
        Ok(claimed == 1)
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

/// A site that was changed, with how often it was opened today, or why it was not.
type Done = anyhow::Result<Result<(Site, i64), Refused>>;

/// Makes one change to a site.
fn make(db: &Transaction<'_>, site: &Site, change: &Change<'_>, asks: &Asks<'_>) -> Done {
    let Some(showing) = (asks.showing)()? else {
        return Ok(Err(Refused::Unwelcome));
    };
    let next = match next(db, site, change, showing)? {
        Ok(next) => next,
        Err(refused) => return Ok(Err(refused)),
    };
    db.execute(
        "UPDATE site SET title = ?, visibility = ?, expires = ? WHERE site_id = ?",
        params![next.title, next.visibility, next.expires, next.id],
    )?;
    if let Action::Release(files) = change.action {
        db.execute(
            "DELETE FROM asset WHERE site_id = ? AND version <> ?",
            params![next.id, next.previous],
        )?;
        let mut keep = db.prepare_cached(
            "INSERT INTO asset (site_id, version, path, data) VALUES (?, ?, ?, ?)",
        )?;
        for (path, data) in files {
            keep.execute(params![next.id, next.version, path, data])?;
        }
    }
    db.execute(
        "INSERT OR REPLACE INTO head (site_id, version, previous, revision, updated) \
         VALUES (?, ?, ?, ?, ?)",
        params![
            next.id,
            next.version,
            next.previous,
            next.revision,
            next.updated.unwrap_or_default()
        ],
    )?;
    if (asks.is_stopped)() {
        return Ok(Err(Refused::Invalid(TEXTS.at("cancelled").words())));
    }
    let views = views(db, &next.id)?;
    Ok(Ok((next, views)))
}

/// The bytes an account's releases take without those that a new one of `site` replaces.
fn kept(db: &Transaction<'_>, site: &Site) -> rusqlite::Result<i64> {
    db.prepare_cached(
        "SELECT coalesce(sum(length(data)), 0) FROM asset JOIN site USING(site_id) \
         WHERE profile = ? AND (site_id <> ? OR version = ?)",
    )?
    .query_row(params![site.profile, site.id, site.version], |row| {
        row.get(0)
    })
}

/// A site as `change` leaves it, when it may.
fn next(
    db: &Transaction<'_>,
    site: &Site,
    change: &Change<'_>,
    showing: Showing,
) -> rusqlite::Result<Result<Site, Refused>> {
    let invalid = |name| Ok(Err(Refused::Invalid(TEXTS.at(name).words())));
    let resumes = matches!(change.action, Action::Resume);
    let rolls_back = matches!(change.action, Action::Rollback);
    let files = match change.action {
        Action::Release(files) => Some(files),
        _ => None,
    };
    let brings_content = rolls_back || files.is_some();
    if site.revision != change.revision {
        return Ok(Err(Refused::Conflict(TEXTS.at("changed").words().into())));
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
    if resumes || change.hours.is_some() || (brings_content && site.expires <= clock()) {
        next.expires = clock() + change.hours.unwrap_or(HOURS) * HOUR;
    }
    if rolls_back {
        if site.previous == 0 {
            return invalid("no_earlier");
        }
        (next.version, next.previous) = (site.previous, site.version);
        next.updated = Some(clock());
    }
    let page = if let Some(files) = files {
        let Some(page) = files.get(PAGE).filter(|page| !page.is_empty()) else {
            return invalid("empty");
        };
        let new: usize = files.values().map(Vec::len).sum();
        let new = i64::try_from(new).unwrap_or(LARGEST);
        if kept(db, site)? + new > LARGEST {
            return invalid("full");
        }
        (next.version, next.previous) = (next.revision, site.version);
        next.updated = Some(clock());
        i64::try_from(page.len()).ok()
    } else if next.version == 0 {
        return Ok(Ok(next));
    } else {
        db.prepare_cached(
            "SELECT length(data) FROM asset WHERE site_id = ? AND version = ? AND path = ?",
        )?
        .query_row(params![next.id, next.version, PAGE], |row| row.get(0))
        .optional()?
    };
    let Some(page) = page.filter(|page| *page > 0) else {
        return invalid("unverified");
    };
    let is_published = !site.is_public() && next.is_public();
    if resumes || brings_content || is_published {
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

/// Forgets what requests began with that nobody goes on with any more.
fn forget(db: &Transaction<'_>) -> rusqlite::Result<()> {
    let old = clock() - KEEPS_TURNS;
    db.execute("DELETE FROM site_turn WHERE started < ?", [old])?;
    Ok(())
}

fn begun(db: &Transaction<'_>, profile: &str, request: &str) -> rusqlite::Result<(Value, bool)> {
    let kept = db
        .prepare_cached("SELECT snapshot, claimed FROM site_turn WHERE profile = ? AND run = ?")?
        .query_row([profile, request], |row| {
            Ok((row.get::<_, String>(0)?, row.get(1)?))
        })
        .optional()?;
    let (sites, is_claimed) = kept.unwrap_or_default();
    let sites = serde_json::from_str(&sites).unwrap_or_else(|_| Value::Array(Vec::new()));
    Ok((sites, is_claimed))
}

#[cfg(test)]
pub(crate) mod tests {
    use serde_json::json;

    use super::*;
    use crate::store::tests::Kept;

    pub(crate) const TURNS: &str = "CREATE TABLE site_turn (profile TEXT NOT NULL, run TEXT NOT NULL, \
         started REAL NOT NULL, snapshot TEXT NOT NULL, claimed INTEGER NOT NULL DEFAULT 0, \
         PRIMARY KEY(profile, run))";
    const SCHEMA: &str = "CREATE TABLE site (site_id TEXT PRIMARY KEY, profile TEXT, rel TEXT, title TEXT, \
         visibility TEXT, created REAL, expires REAL, UNIQUE(profile, rel)); \
         CREATE TABLE head (site_id TEXT PRIMARY KEY, version INTEGER, previous INTEGER, revision INTEGER, \
         updated REAL); \
         CREATE TABLE asset (site_id TEXT, version INTEGER, path TEXT, data BLOB, \
         PRIMARY KEY(site_id, version, path)); \
         CREATE TABLE site_view (site_id TEXT, day INTEGER, views INTEGER)";

    fn files(page: &str) -> Files {
        Files::from([(PAGE.to_owned(), page.as_bytes().to_vec())])
    }

    #[test]
    fn a_request_changes_a_site_once_and_as_it_was_when_it_began() {
        let kept = Kept::new(TURNS);
        let sites = Sites::new(kept.db());
        let (first, later) = (json!([{"id": "a", "revision": 1}]), json!([]));
        assert_eq!(sites.keep("me", "r", &first).unwrap(), first);
        assert_eq!(sites.keep("me", "r", &later).unwrap(), first);
        assert_eq!(sites.kept("me", "r").unwrap(), (first.clone(), false));
        // Of another account, or one that nobody kept.
        for (profile, request) in [("you", "r"), ("me", "other")] {
            assert_eq!(sites.kept(profile, request).unwrap(), (json!([]), false));
            assert!(!sites.claim(profile, request).unwrap());
        }
        assert!(sites.claim("me", "r").unwrap());
        assert!(!sites.claim("me", "r").unwrap());
        assert_eq!(sites.keep("me", "r", &later).unwrap(), first);
        assert!(!sites.claim("me", "r").unwrap());

        let age = |days: f64| {
            let started = clock() - days * 24.0 * HOUR;
            let set = "UPDATE site_turn SET started = ?";
            sites.db.change(|db| db.execute(set, [started])).unwrap();
        };
        age(6.9);
        assert_eq!(sites.kept("me", "r").unwrap(), (first, true));
        age(7.1);
        assert_eq!(sites.kept("me", "r").unwrap(), (json!([]), false));
    }

    /// A stop comes after everything was written, and still leaves nothing of it.
    #[test]
    fn what_is_stopped_or_unwelcome_leaves_the_file_as_it_was() {
        let kept = Kept::new(SCHEMA);
        let sites = Sites::new(kept.db());
        let shown = || {
            Ok(Some(Showing {
                left: None,
                is_shown: true,
            }))
        };
        let new = New {
            profile: "me",
            folder: "web",
            title: "Web",
            visibility: "private",
            hours: 1.0,
            is_first: false,
        };
        let asks = |is_stopped| Asks {
            showing: &shown,
            is_stopped,
        };
        let stopped = sites.create(&new, &files("one"), &asks(&|| true)).unwrap();
        let words = TEXTS.at("cancelled").words();
        assert_eq!(stopped.unwrap_err(), Refused::Invalid(words));
        assert!(sites.of("me").unwrap().is_empty());

        let (site, _) = sites
            .create(&new, &files("one"), &asks(&|| false))
            .unwrap()
            .unwrap();
        let two = files("two");
        let change = Change {
            revision: 1,
            action: Action::Release(&two),
            title: "Web",
            visibility: "private",
            hours: None,
        };
        let gone = Asks {
            showing: &|| Ok(None),
            is_stopped: &|| false,
        };
        let hidden = Asks {
            showing: &|| {
                Ok(Some(Showing {
                    left: None,
                    is_shown: false,
                }))
            },
            is_stopped: &|| false,
        };
        let failed = Asks {
            showing: &|| anyhow::bail!("no answer"),
            is_stopped: &|| false,
        };
        let stopped = sites.change(&site.id, &change, &asks(&|| true)).unwrap();
        assert_eq!(stopped.unwrap_err(), Refused::Invalid(words));
        let gone = sites.change(&site.id, &change, &gone).unwrap();
        assert_eq!(gone.unwrap_err(), Refused::Unwelcome);
        let hidden = sites.change(&site.id, &change, &hidden).unwrap();
        let words = TEXTS.at("not_shown").words();
        assert_eq!(hidden.unwrap_err(), Refused::Invalid(words));
        assert!(sites.change(&site.id, &change, &failed).is_err());
        let now = sites.get(&site.id).unwrap().unwrap();
        assert_eq!((now.version, now.revision), (1, 1));
        assert_eq!(**sites.file(&now, PAGE).unwrap().unwrap(), *b"one");

        let (now, _) = sites
            .change(&site.id, &change, &asks(&|| false))
            .unwrap()
            .unwrap();
        assert_eq!((now.version, now.previous, now.revision), (2, 1, 2));
        assert_eq!(**sites.file(&now, PAGE).unwrap().unwrap(), *b"two");
    }
}
