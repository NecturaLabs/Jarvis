//! The saved login: a private file that Python and Rust both read, refresh and write.
//!
//! Spotify may give a new refresh token with each refresh, and the old one then stops working. So
//! only the holder of the lock on `<file>.lock` refreshes, it reads the file again first, and a
//! refresh that began goes on to its end even when nobody waits for it any more.

use std::{
    fs::{File, OpenOptions, Permissions, TryLockError},
    io::{self, Write as _},
    os::unix::fs::{MetadataExt as _, OpenOptionsExt as _, PermissionsExt as _},
    path::{Path, PathBuf},
    sync::Arc,
};

use jarvis_system::{file::read_private, until::Until};
use jarvis_tools_web::{client::Client, service, text, wire::Later};
use rustix::fs::OFlags;
use serde::Deserialize;
use serde_json::{Map, Value, json};
use tokio::{
    sync::{Mutex, RwLock},
    time::{Duration, sleep},
};

use crate::{
    facts::{FACTS, say},
    failed::{Done, Failed, Kind},
    names,
    net::{self, Letter, Said},
    world::World,
};

/// How often someone who waits for a login's lock tries again.
const AGAIN: Duration = Duration::from_millis(20);

/// Whose login it is: the developer app and the file it is saved in.
#[derive(Clone, Debug, PartialEq, Eq, Deserialize)]
pub struct Login {
    pub client_id: String,
    pub file: PathBuf,
}

/// Held by every refresh under way. Who takes it whole has waited for all of them.
pub type Refreshing = Arc<RwLock<()>>;

#[derive(Clone)]
pub struct Tokens {
    login: Login,
    client: Client,
    world: Arc<dyn World>,
    refreshing: Refreshing,
    /// The access token handed out last. One refresh or read at a time.
    last: Arc<Mutex<Option<String>>>,
}

/// What the file holds.
#[derive(Clone)]
pub struct Record {
    access_token: String,
    refresh_token: String,
    expires_at: f64,
    scope: String,
    authorized_at: Option<f64>,
}

/// A token answer that can be used.
struct Grant {
    access_token: String,
    refresh_token: Option<String>,
    expires_in: f64,
    scope: String,
}

fn auth(name: &str) -> Failed {
    let step = names::step("login");
    Failed::new(Kind::Auth, say("login", name, &[("step", &step)]))
}

/// A login that came and is lost, because of the disk.
fn unsaved(error: &io::Error) -> Failed {
    let why = error.to_string();
    Failed::new(Kind::Auth, say("login", "unsaved", &[("why", &why)]))
}

fn down() -> Failed {
    let step = names::step("no_retry");
    Failed::new(Kind::Auth, say("login", "down", &[("step", &step)]))
}

impl Tokens {
    pub fn new(
        login: Login,
        client: Client,
        world: Arc<dyn World>,
        refreshing: Refreshing,
    ) -> Self {
        Self {
            login,
            client,
            world,
            refreshing,
            last: Arc::default(),
        }
    }

    /// The scopes the login was granted, or `None` when that is not known.
    pub fn granted(&self) -> Option<Vec<String>> {
        let scope = load(&self.login.file).ok()?.scope;
        let scopes: Vec<String> = scope
            .split(text::is_space)
            .filter(|scope| !scope.is_empty())
            .map(str::to_owned)
            .collect();
        (!scopes.is_empty()).then_some(scopes)
    }

    /// A current access token. A forced refresh is skipped when the token this one handed out has
    /// been replaced by someone else meanwhile.
    pub async fn access(&self, force: bool) -> Done<String> {
        let mut last = self.last.clone().lock_owned().await;
        if !force {
            let record = load(&self.login.file)?;
            if is_fresh(&record, self.world.wall().await) {
                *last = Some(record.access_token.clone());
                return Ok(record.access_token);
            }
        }
        // Whoever stops waiting here leaves the line. What has begun after it goes on to its end.
        let held = hold(&self.login.file).await;
        let held = held.map_err(|_| auth("unreadable"))?;
        let this = self.clone();
        let under_way = self.refreshing.clone().read_owned().await;
        let refresh = tokio::spawn(async move {
            let token = this.refresh(force, last.as_deref()).await;
            if let Ok(token) = &token {
                *last = Some(token.clone());
            }
            drop((held, under_way));
            token
        });
        refresh.await.unwrap_or_else(|_| Err(down()))
    }

    /// Renews the login for the holder of its lock.
    async fn refresh(&self, force: bool, last: Option<&str>) -> Done<String> {
        let record = load(&self.login.file)?;
        let replaced = last.is_some_and(|last| last != record.access_token);
        let usable = if force {
            replaced
        } else {
            is_fresh(&record, self.world.wall().await)
        };
        if usable {
            return Ok(record.access_token);
        }
        let grant = self
            .grant(
                &[
                    ("grant_type", "refresh_token"),
                    ("refresh_token", &record.refresh_token),
                    ("client_id", &self.login.client_id),
                ],
                None,
            )
            .await?;
        let renewed = Record {
            access_token: grant.access_token,
            refresh_token: grant.refresh_token.unwrap_or(record.refresh_token),
            expires_at: self.world.wall().await + grant.expires_in,
            scope: if grant.scope.is_empty() {
                record.scope
            } else {
                grant.scope
            },
            authorized_at: record.authorized_at,
        };
        save(&self.login.file, &renewed).map_err(|_| auth("unreadable"))?;
        Ok(renewed.access_token)
    }

    /// Exchanges the code a login came back with, and saves what it grants over any older login.
    /// After `until` the code is not sent.
    ///
    /// The login's lock is held from before the exchange until after the save, so one that is taken
    /// away meanwhile is taken away after it. `may_save` is asked right before the save. A folder
    /// that was deleted meanwhile is not made again.
    pub async fn exchange(
        &self,
        [code, callback, verifier]: [&str; 3],
        until: Until,
        may_save: Later<'_, bool>,
    ) -> Done<()> {
        let _last = self.last.lock().await;
        let held = hold(&self.login.file).await;
        let held = held.map_err(|error| unsaved(&error))?;
        let _under_way = self.refreshing.clone().read_owned().await;
        let form = [
            ("grant_type", "authorization_code"),
            ("code", code),
            ("redirect_uri", callback),
            ("client_id", &self.login.client_id),
            ("code_verifier", verifier),
        ];
        let grant = self.grant(&form, Some(until)).await?;
        let Some(refresh_token) = grant.refresh_token else {
            return Err(Failed::new(Kind::Auth, say("login", "no_refresh", &[])));
        };
        let now = self.world.wall().await;
        let record = Record {
            access_token: grant.access_token,
            refresh_token,
            expires_at: now + grant.expires_in,
            scope: grant.scope,
            authorized_at: Some(now),
        };
        if !may_save.await || !is_at(&held, &lock_of(&self.login.file)) {
            return Err(auth("missing"));
        }
        save(&self.login.file, &record).map_err(|error| unsaved(&error))
    }

    async fn grant(&self, form: &[(&str, &str)], until: Option<Until>) -> Done<Grant> {
        let pairs: Vec<(&str, String)> = form.iter().map(|(k, v)| (*k, (*v).to_owned())).collect();
        let letter = Letter {
            method: http::Method::POST,
            url: &FACTS.token,
            body: Some(("application/x-www-form-urlencoded", text::query(&pairs))),
            token: None,
            until,
        };
        let said = net::send(&self.client, letter, FACTS.limits.token_s, false)
            .await
            .map_err(|_| down())?;
        granted(&said, form[0].1 == "refresh_token")
    }
}

fn granted(said: &Said, refreshing: bool) -> Done<Grant> {
    if said.status >= 500 {
        return Err(down());
    }
    let body: Map<String, Value> = service::json(&said.body).unwrap_or_default();
    if said.status != 200 {
        let code = body.get("error").and_then(Value::as_str);
        let code = code.filter(|code| is_error_code(code));
        if refreshing && said.status == 400 && code == Some("invalid_grant") {
            return Err(Failed {
                kind: Kind::Expired,
                ..auth("expired")
            });
        }
        return Err(match code {
            None => Failed::new(Kind::Auth, say("login", "refused", &[])),
            Some(code) => Failed {
                outside: true,
                ..Failed::new(Kind::Auth, say("login", "refused_why", &[("code", code)]))
            },
        });
    }
    let of = |key: &str| {
        let text = body.get(key).and_then(Value::as_str);
        text.filter(|text| !text.is_empty()).map(str::to_owned)
    };
    let expires_in = body.get("expires_in").and_then(Value::as_f64);
    match (of("access_token"), expires_in) {
        (Some(access_token), Some(expires_in)) => Ok(Grant {
            access_token,
            refresh_token: of("refresh_token"),
            expires_in,
            scope: of("scope").unwrap_or_default(),
        }),
        _ => Err(Failed::new(Kind::Auth, say("login", "unusable", &[]))),
    }
}

/// An OAuth error code is a few lower-case words. Anything else is not repeated.
pub fn is_error_code(code: &str) -> bool {
    (1..=40).contains(&code.len()) && code.bytes().all(|b| matches!(b, b'a'..=b'z' | b'_'))
}

fn is_fresh(record: &Record, now: f64) -> bool {
    record.expires_at - FACTS.limits.expiry_margin_s > now
}

/// Whether a login is saved, also one that is damaged or cannot be read.
pub fn has_login(file: &Path) -> bool {
    !matches!(read_private(file), Ok(None))
}

/// Deletes a saved login, once no refresh of it is under way.
pub async fn forget(file: &Path) -> Done<()> {
    let _held = hold(file).await.map_err(|_| auth("unreadable"))?;
    sweep(file);
    match std::fs::remove_file(file) {
        Err(error) if error.kind() != io::ErrorKind::NotFound => Err(auth("unreadable")),
        _ => Ok(()),
    }
}

fn load(file: &Path) -> Done<Record> {
    let text = match read_private(file) {
        Err(_) => return Err(auth("unreadable")),
        Ok(None) => return Err(auth("missing")),
        Ok(Some(text)) => text,
    };
    record(&text).ok_or_else(|| auth("damaged"))
}

fn record(text: &str) -> Option<Record> {
    let data: Map<String, Value> = serde_json::from_str(text).ok()?;
    let of = |key: &str| data.get(key).and_then(Value::as_str);
    let token = |key: &str| of(key).filter(|token| !token.is_empty()).map(str::to_owned);
    Some(Record {
        access_token: token("access_token")?,
        refresh_token: token("refresh_token")?,
        expires_at: data.get("expires_at")?.as_f64()?,
        scope: of("scope").unwrap_or_default().to_owned(),
        authorized_at: data.get("authorized_at").and_then(Value::as_f64),
    })
}

/// Replaces the file whole, so a reader finds the old login or the new one and nothing between. Only
/// for the holder of its lock.
fn save(path: &Path, record: &Record) -> io::Result<()> {
    let mut held = json!({
        "access_token": record.access_token,
        "expires_at": record.expires_at,
        "refresh_token": record.refresh_token,
        "scope": record.scope,
    });
    if let (Some(at), Some(held)) = (record.authorized_at, held.as_object_mut()) {
        held.insert("authorized_at".into(), at.into());
    }
    sweep(path);
    let (folder, name) = place(path)?;
    let chance = getrandom::u64().map_err(io::Error::other)?;
    let beside = folder.join(format!(".{name}.{chance:016x}.tmp"));
    let written = (|| {
        let mut file = OpenOptions::new()
            .write(true)
            .create_new(true)
            .mode(0o600)
            .open(&beside)?;
        file.set_permissions(Permissions::from_mode(0o600))?;
        file.write_all(serde_json::to_string_pretty(&held)?.as_bytes())?;
        file.sync_all()?;
        std::fs::rename(&beside, path)
    })();
    if written.is_err() {
        let _ = std::fs::remove_file(&beside);
    }
    written?;
    File::open(folder)?.sync_all()
}

/// Deletes the logins that a program left beside the file when it ended before it had put them there.
/// Whoever writes one, Python too, holds the lock on it.
fn sweep(path: &Path) {
    let Ok((folder, name)) = place(path) else {
        return;
    };
    let start = format!(".{name}.");
    for left in std::fs::read_dir(folder).into_iter().flatten().flatten() {
        let is_ours = |name: &str| name.starts_with(&start) && name.ends_with(".tmp");
        if left.file_name().to_str().is_some_and(is_ours) {
            let _ = std::fs::remove_file(left.path());
        }
    }
}

fn place(path: &Path) -> io::Result<(&Path, String)> {
    let folder = path.parent().ok_or(io::ErrorKind::InvalidInput)?;
    let name = path.file_name().ok_or(io::ErrorKind::InvalidInput)?;
    Ok((folder, name.to_string_lossy().into_owned()))
}

/// The file whose lock guards the login.
fn lock_of(path: &Path) -> PathBuf {
    let mut lock = path.as_os_str().to_owned();
    lock.push(".lock");
    lock.into()
}

/// Whether `held` is still what is at `path`, and not of a folder that was deleted.
fn is_at(held: &File, path: &Path) -> bool {
    let place = |found: std::fs::Metadata| (found.dev(), found.ino());
    let there = path.symlink_metadata().map(place);
    matches!((held.metadata().map(place), there), (Ok(held), Ok(there)) if held == there)
}

/// Waits for the lock Python takes as well. It is let go when the file is closed. Whoever stops
/// waiting leaves nothing behind, and no folder is made for it.
async fn hold(path: &Path) -> io::Result<File> {
    let lock = lock_of(path);
    let opened = tokio::task::spawn_blocking(move || -> io::Result<File> {
        let file = OpenOptions::new()
            .read(true)
            .write(true)
            .create(true)
            .truncate(false)
            .mode(0o600)
            .custom_flags(OFlags::NOFOLLOW.bits().cast_signed())
            .open(lock)?;
        file.set_permissions(Permissions::from_mode(0o600))?;
        Ok(file)
    });
    let file = opened.await.map_err(io::Error::other)??;
    loop {
        match file.try_lock() {
            Ok(()) => return Ok(file),
            Err(TryLockError::WouldBlock) => sleep(AGAIN).await,
            Err(TryLockError::Error(error)) if error.kind() == io::ErrorKind::Interrupted => {}
            Err(TryLockError::Error(error)) => return Err(error),
        }
    }
}
