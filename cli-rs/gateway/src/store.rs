//! The filenames, file locks and login identity are shared with the Python CLI.
use std::{
    fs::{self, File, OpenOptions},
    io::{self, Read, Write},
    path::Path,
    time::{Duration, SystemTime},
};

use serde_json::{Value, json};
use sha2::{Digest, Sha256};

use crate::{
    http::{Budget, Failure, Result, now},
    normalize_server_url,
};

/// How long an access token lasts when the server does not say.
const TOKEN_S: f64 = jarvis_contracts::LIMITS
    .at("device_code")
    .at("token_s")
    .whole() as f64;

const AUTH: &str = "tester-auth.json";
const INVALID: &str = "Saved sign-in data is invalid. Run jarvis login.";
const STORAGE: &str = "Cannot access the saved sign-in.";
const MAX_SAVED: u64 = 64 * 1024;

pub(crate) fn changed() -> Failure {
    Failure::new("invalid_token", "The sign-in changed. Start a new session.")
}

pub(crate) fn unix_seconds() -> f64 {
    SystemTime::now()
        .duration_since(SystemTime::UNIX_EPOCH)
        .unwrap_or_default()
        .as_secs_f64()
}

pub(crate) struct Grant {
    pub server: String,
    pub scope: String,
    pub access: String,
    pub refresh: String,
    pub expires: f64,
}

fn field<'a>(body: &'a Value, key: &str) -> Option<&'a str> {
    body[key]
        .as_str()
        .filter(|t| !t.is_empty() && t.bytes().all(|b| b.is_ascii_graphic()))
}

pub(crate) fn digest(value: &str) -> String {
    use std::fmt::Write;
    let mut hex = String::with_capacity(64);
    for byte in Sha256::digest(value) {
        write!(hex, "{byte:02x}").expect("write to string");
    }
    hex
}

impl Grant {
    pub fn parse(bytes: &[u8]) -> Result<Self> {
        let invalid = || Failure::new("invalid_token", INVALID);
        let data: Value = serde_json::from_slice(bytes).map_err(|_| invalid())?;
        let refresh = field(&data, "refresh_token").ok_or_else(invalid)?;
        Ok(Self {
            server: normalize_server_url(data["server"].as_str().ok_or_else(invalid)?)
                .map_err(|_| invalid())?,
            access: field(&data, "access_token").ok_or_else(invalid)?.into(),
            refresh: refresh.into(),
            scope: field(&data, "login_id")
                .map(str::to_owned)
                .unwrap_or_else(|| digest(refresh)),
            expires: data["expires_at"].as_f64().ok_or_else(invalid)?,
        })
    }

    pub fn from_token(server: &str, token: &Value, scope: Option<&str>) -> Result<Value> {
        let access = field(token, "access_token").ok_or_else(Failure::invalid)?;
        let refresh = field(token, "refresh_token").ok_or_else(Failure::invalid)?;
        let lifetime = match token.get("expires_in") {
            None => TOKEN_S,
            Some(v) => v
                .as_f64()
                .filter(|n| *n > 0.0)
                .ok_or_else(Failure::invalid)?,
        };
        let mut data = json!({
            "server":server, "access_token":access, "refresh_token":refresh,
            "expires_at":unix_seconds()+lifetime
        });
        if let Some(scope) = scope {
            data["login_id"] = json!(scope);
        }
        Ok(data)
    }
}

fn storage(_: io::Error) -> Failure {
    Failure::new("storage", STORAGE)
}

fn prepare(state: &Path) -> io::Result<()> {
    let mut builder = fs::DirBuilder::new();
    #[cfg(unix)]
    {
        use std::os::unix::fs::DirBuilderExt;
        builder.mode(0o700);
    }
    builder.recursive(true).create(state)?;
    if !state.symlink_metadata()?.is_dir() {
        return Err(io::Error::other("Invalid state folder."));
    }
    Ok(())
}

#[cfg(unix)]
fn no_follow(options: &mut OpenOptions) {
    use rustix::fs::OFlags;
    use std::os::unix::fs::OpenOptionsExt;
    options.custom_flags((OFlags::NOFOLLOW | OFlags::NONBLOCK).bits() as i32);
}

#[cfg(unix)]
fn lease(path: &Path) -> io::Result<File> {
    use std::os::unix::fs::OpenOptionsExt;
    let mut options = File::options();
    no_follow(&mut options);
    let file = options.create(true).write(true).mode(0o600).open(path)?;
    if !file.metadata()?.is_file() {
        return Err(io::Error::other("Invalid sign-in lock."));
    }
    file.try_lock()?;
    Ok(file)
}

#[cfg(windows)]
fn lease(path: &Path) -> io::Result<File> {
    use std::os::windows::fs::OpenOptionsExt;
    const FILE_FLAG_DELETE_ON_CLOSE: u32 = 0x04000000;
    File::options()
        .write(true)
        .create_new(true)
        .share_mode(0)
        .custom_flags(FILE_FLAG_DELETE_ON_CLOSE)
        .open(path)
}

pub(crate) fn lock(state: &Path, suffix: &str, budget: Budget<'_>) -> Result<File> {
    prepare(state).map_err(storage)?;
    let path = state.join(AUTH).with_extension(suffix);
    let end = now() + Duration::from_secs(20);
    loop {
        budget.check()?;
        match lease(&path) {
            Ok(file) => return Ok(file),
            Err(error)
                if matches!(
                    error.kind(),
                    io::ErrorKind::WouldBlock | io::ErrorKind::AlreadyExists
                ) && now() < end =>
            {
                budget.pause(Duration::from_millis(20))?
            }
            Err(error) => return Err(storage(error)),
        }
    }
}

pub(crate) fn snapshot(state: &Path) -> Result<Option<Vec<u8>>> {
    let path = state.join(AUTH);
    let mut options = OpenOptions::new();
    #[cfg(unix)]
    no_follow(&mut options);
    #[cfg(windows)]
    if path.is_symlink() {
        return Err(Failure::new("storage", STORAGE));
    }
    let file = match options.read(true).open(path) {
        Err(e) if e.kind() == io::ErrorKind::NotFound => return Ok(None),
        result => result.map_err(storage)?,
    };
    if !file.metadata().map_err(storage)?.is_file() {
        return Err(Failure::new("storage", STORAGE));
    }
    let mut bytes = Vec::new();
    file.take(MAX_SAVED + 1)
        .read_to_end(&mut bytes)
        .map_err(storage)?;
    if bytes.len() as u64 > MAX_SAVED {
        return Err(Failure::new("storage", INVALID));
    }
    Ok(Some(bytes))
}

pub(crate) fn load(state: &Path) -> Result<(Grant, Vec<u8>)> {
    let bytes = snapshot(state)?
        .ok_or_else(|| Failure::new("invalid_token", "Not signed in. Run `jarvis login` first."))?;
    Ok((Grant::parse(&bytes)?, bytes))
}

// Verify both the login and the ability to create a replacement before spending a grant.
pub(crate) fn writable(state: &Path) -> Result<()> {
    fn check(state: &Path) -> io::Result<()> {
        let path = state.join(AUTH);
        #[cfg(unix)]
        {
            use rustix::fs::{Access, access};
            access(state, Access::WRITE_OK)?;
            access(&path, Access::WRITE_OK)?;
        }
        if path.metadata()?.permissions().readonly() {
            return Err(io::Error::other("Read-only login."));
        }
        tempfile::NamedTempFile::new_in(state)?;
        Ok(())
    }
    check(state).map_err(|_| {
        Failure::new(
            "storage",
            "Saved sign-in is read-only. Restore write access.",
        )
    })
}

pub(crate) fn save(
    state: &Path,
    previous: Option<&[u8]>,
    data: &Value,
    budget: Budget<'_>,
) -> Result<()> {
    let _lock = lock(state, "lock", budget)?;
    if snapshot(state)?.as_deref() != previous {
        return Err(changed());
    }
    #[cfg(unix)]
    {
        use std::os::unix::fs::PermissionsExt;
        fs::set_permissions(state, fs::Permissions::from_mode(0o700)).map_err(storage)?;
    }
    let mut tmp = tempfile::Builder::new()
        .prefix(".tester-auth.json.")
        .tempfile_in(state)
        .map_err(storage)?;
    #[cfg(unix)]
    {
        use std::os::unix::fs::PermissionsExt;
        tmp.as_file()
            .set_permissions(fs::Permissions::from_mode(0o600))
            .map_err(storage)?;
    }
    let bytes = serde_json::to_vec_pretty(data).map_err(|_| Failure::invalid())?;
    if bytes.len() as u64 >= MAX_SAVED {
        return Err(Failure::invalid());
    }
    tmp.write_all(&bytes).map_err(storage)?;
    tmp.write_all(b"\n").map_err(storage)?;
    tmp.as_file().sync_all().map_err(storage)?;
    tmp.persist(state.join(AUTH))
        .map_err(|e| storage(e.error))?;
    Ok(())
}

pub(crate) fn clear(state: &Path, previous: &[u8], budget: Budget<'_>) -> Result<()> {
    let _lock = lock(state, "lock", budget)?;
    if snapshot(state)?.as_deref() != Some(previous) {
        return Err(changed());
    }
    fs::remove_file(state.join(AUTH)).map_err(storage)
}
