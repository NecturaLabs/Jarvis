//! `jarvisctl status` while the voice service runs: what it says of itself on its control socket.

use std::{
    env, fs,
    io::{BufRead as _, BufReader, ErrorKind, Read as _, Write as _},
    os::unix::net::UnixStream,
    path::PathBuf,
    time::Duration,
};

use jarvis_program::pyjson;
use jarvis_settings::{folders::Folders, parse};
use serde_json::{Map, Value, json};

use crate::line::Asked;

/// How long the service has to answer here. Python then asks once more, and longer.
const ANSWER: Duration = Duration::from_secs(2);
/// More than any status.
const LONGEST: u64 = 1 << 20;

/// The answer, or `None` for Python: without the service it asks the model server.
pub fn answer(asked: &Asked, agent: bool) -> Option<String> {
    if asked.has("--performance") || settings()?["strata"]["mode"] != "local" {
        return None;
    }
    let mut shown = ask()?;
    if shown.shift_remove("ok")? != true {
        return None;
    }
    shown.insert("running".into(), true.into());
    // This process is in live, or it would not answer. A service in the sandbox is being moved.
    let profile = shown
        .get("profile")
        .and_then(Value::as_str)
        .unwrap_or("live")
        .to_owned();
    shown.insert("profile".into(), profile.clone().into());
    if profile != "live" {
        shown.insert("switching_to".into(), "live".into());
    }
    if agent {
        let mut whole = Map::new();
        whole.extend([
            ("command".into(), json!("status")),
            ("ok".into(), true.into()),
        ]);
        whole.insert("exit".into(), 0.into());
        whole.extend(shown);
        return Some(pyjson::dumps_letters(&Value::Object(whole)) + "\n");
    }
    if asked.has("--json") {
        return Some(pyjson::dumps(&Value::Object(shown)) + "\n");
    }
    if shown.contains_key("error") {
        return None;
    }
    let state = shown.get("state")?.as_str()?;
    let model = match shown.get("model")?.as_str()? {
        _ if state == "model loading" => String::new(),
        "unreachable" => ", model: server unreachable".into(),
        "missing" => ", model: file missing (is its drive mounted?)".into(),
        model => format!(", model: {model}"),
    };
    Some(format!("jarvis: {state}{model}, profile: {profile}\n"))
}

/// The settings. `None` when Python has something to say about them.
pub fn settings() -> Option<Map<String, Value>> {
    let folders = Folders::of_user()?;
    let file = folders.config.join("jarvis-host/config.toml");
    let text = match fs::read_to_string(file) {
        Err(missing) if missing.kind() == ErrorKind::NotFound => String::new(),
        read => read.ok()?,
    };
    let read = parse(&text, &folders).ok()?;
    let said_nothing = read.migration.notes.is_empty();
    said_nothing.then_some(read.values)
}

/// Asks the service for its status.
fn ask() -> Option<Map<String, Value>> {
    let runtime = env::var_os("XDG_RUNTIME_DIR").map(PathBuf::from);
    let runtime = runtime
        .filter(|folder| folder.is_absolute())
        .unwrap_or_else(|| {
            PathBuf::from(format!("/run/user/{}", rustix::process::getuid().as_raw()))
        });
    let mut service = UnixStream::connect(runtime.join("jarvis-host/control.sock")).ok()?;
    service.set_read_timeout(Some(ANSWER)).ok()?;
    service.set_write_timeout(Some(ANSWER)).ok()?;
    service.write_all(b"{\"command\": \"status\"}\n").ok()?;
    let mut line = Vec::new();
    BufReader::new(service.take(LONGEST))
        .read_until(b'\n', &mut line)
        .ok()?;
    serde_json::from_slice(&line).ok()
}
