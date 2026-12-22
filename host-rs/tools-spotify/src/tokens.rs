//! The saved login: a private file that Python and Rust both read, refresh and write.
//!
//! Spotify may give a new refresh token with each refresh, and the old one then stops working. So
//! only the holder of the lock on `<file>.lock` refreshes, it reads the file again first, and a
//! refresh that began goes on to its end even when nobody waits for it any more.

use std::{
    fs::{File, OpenOptions, Permissions},
    io::{self, Read as _, Write as _},
    os::unix::fs::{
        DirBuilderExt as _, MetadataExt as _, OpenOptionsExt as _, PermissionsExt as _,
    },
    path::{Path, PathBuf},
    sync::Arc,
};

use jarvis_tools_web::{client::Client, service, text};
use rustix::{fs::OFlags, io::Errno, process};
use serde::Deserialize;
use serde_json::{Map, Value, json};
use tokio::sync::{Mutex, RwLock};

use crate::{
    facts::{FACTS, say},
    failed::{Done, Failed, Kind},
    names,
    net::{self, Letter, Said},
    world::World,
};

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
        let this = self.clone();
        let under_way = self.refreshing.clone().read_owned().await;
        let refresh = tokio::spawn(async move {
            let token = this.refresh(force, last.as_deref()).await;
            if let Ok(token) = &token {
                *last = Some(token.clone());
            }
            drop(under_way);
            token
        });
        refresh.await.unwrap_or_else(|_| Err(down()))
    }

    async fn refresh(&self, force: bool, last: Option<&str>) -> Done<String> {
        let _held = hold(&self.login.file).await?;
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
            .grant(&[
                ("grant_type", "refresh_token"),
                ("refresh_token", &record.refresh_token),
                ("client_id", &self.login.client_id),
            ])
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
    pub async fn exchange(&self, code: &str, callback: &str, verifier: &str) -> Done<()> {
        let this = self.clone();
        let form = [code, callback, verifier].map(str::to_owned);
        let under_way = self.refreshing.clone().read_owned().await;
        let exchange = tokio::spawn(async move {
            let done = this.exchanged(&form).await;
            drop(under_way);
            done
        });
        exchange.await.unwrap_or_else(|_| Err(down()))
    }

    async fn exchanged(&self, [code, callback, verifier]: &[String; 3]) -> Done<()> {
        let grant = self
            .grant(&[
                ("grant_type", "authorization_code"),
                ("code", code),
                ("redirect_uri", callback),
                ("client_id", &self.login.client_id),
                ("code_verifier", verifier),
            ])
            .await?;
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
        let _last = self.last.lock().await;
        let _held = hold(&self.login.file).await?;
        save(&self.login.file, &record).map_err(|_| auth("unreadable"))
    }

    async fn grant(&self, form: &[(&str, &str)]) -> Done<Grant> {
        let pairs: Vec<(&str, String)> = form.iter().map(|(k, v)| (*k, (*v).to_owned())).collect();
        let letter = Letter {
            method: http::Method::POST,
            url: &FACTS.token,
            body: Some(("application/x-www-form-urlencoded", text::query(&pairs))),
            token: None,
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
fn is_error_code(code: &str) -> bool {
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
    let _held = hold(file).await?;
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

/// Reads a file that only this user can: opened once, and checked through what was opened.
fn read_private(path: &Path) -> io::Result<Option<String>> {
    let flags = OFlags::NOFOLLOW | OFlags::NONBLOCK;
    let opened = OpenOptions::new()
        .read(true)
        .custom_flags(flags.bits().cast_signed())
        .open(path);
    let mut file = match opened {
        Err(error) if error.kind() == io::ErrorKind::NotFound => return Ok(None),
        opened => opened?,
    };
    let found = file.metadata()?;
    let mine = found.is_file() && found.uid() == process::getuid().as_raw();
    if !mine || found.mode() & 0o077 != 0 {
        return Err(io::ErrorKind::PermissionDenied.into());
    }
    let mut text = String::new();
    file.read_to_string(&mut text)?;
    Ok(Some(text))
}

/// Replaces the file whole, so a reader finds the old login or the new one and nothing between.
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

fn place(path: &Path) -> io::Result<(&Path, String)> {
    let folder = path.parent().ok_or(io::ErrorKind::InvalidInput)?;
    let name = path.file_name().ok_or(io::ErrorKind::InvalidInput)?;
    Ok((folder, name.to_string_lossy().into_owned()))
}

/// Waits for the lock Python takes as well. It is let go when the file is closed.
async fn hold(path: &Path) -> Done<File> {
    let path = path.to_owned();
    let held = tokio::task::spawn_blocking(move || -> io::Result<File> {
        let (folder, name) = place(&path)?;
        std::fs::DirBuilder::new()
            .recursive(true)
            .mode(0o700)
            .create(folder)?;
        let file = OpenOptions::new()
            .read(true)
            .write(true)
            .create(true)
            .truncate(false)
            .mode(0o600)
            .custom_flags(OFlags::NOFOLLOW.bits().cast_signed())
            .open(folder.join(format!("{name}.lock")))?;
        file.set_permissions(Permissions::from_mode(0o600))?;
        loop {
            match file.lock() {
                Err(error) if Errno::from_io_error(&error) == Some(Errno::INTR) => {}
                locked => return locked.map(|()| file),
            }
        }
    });
    match held.await {
        Ok(Ok(file)) => Ok(file),
        _ => Err(auth("unreadable")),
    }
}
