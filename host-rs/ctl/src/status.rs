//! `jarvisctl status`: what the voice service says of itself on its control socket, or the state of
//! the model when it does not run.

use std::{
    env, fs,
    io::{self, ErrorKind, Read as _, Write as _},
    os::unix::net::UnixStream,
    path::{Path, PathBuf},
    thread,
    time::{Duration, Instant},
};

use jarvis_program::pyjson;
use jarvis_services::{Mode, Place, Strata, server::Server};
use jarvis_settings::{folders::Folders, parse};
use rustix::net::{self, AddressFamily, SocketAddrUnix, SocketFlags, SocketType, socket_with};
use serde_json::{Map, Value};

use crate::{
    line::{Asked, LINE},
    performance, profile,
};

/// How long the whole answer may take here. It takes milliseconds. Python then asks once more, and
/// says what is wrong after its own wait, so this one is short.
const ANSWER: Duration = Duration::from_millis(500);
/// More than any answer.
const LONGEST: usize = 1 << 20;

/// The answer and the exit code, or `None` for Python.
pub fn answer(
    asked: &Asked,
    agent: bool,
    Settings { values, notes }: &Settings,
    place: &Place,
) -> Option<(String, u8)> {
    if values["strata"]["mode"] != "local" {
        return None;
    }
    let strata = Strata::of(values, Mode::Normal);
    let server = || Server::of(values, &strata, place);
    let (mut shown, runs) = match ask()? {
        Some(mut reply) => {
            if reply.shift_remove("ok")? != true {
                return None;
            }
            (reply, true)
        }
        None => {
            let mut shown = Map::new();
            shown.insert("state".into(), "unavailable".into());
            shown.insert("paused".into(), false.into());
            let server = server()?;
            let model = server.state()?.unwrap_or_else(|| server.gone().into());
            shown.insert("model".into(), model.into());
            (shown, false)
        }
    };
    shown.insert("running".into(), runs.into());
    // A service in the other profile is being moved.
    let chosen = profile::name(place);
    let profile = shown.get("profile").and_then(Value::as_str);
    let profile = profile.unwrap_or(chosen).to_owned();
    shown.insert("profile".into(), profile.clone().into());
    if profile != chosen {
        shown.insert("switching_to".into(), chosen.into());
    }
    let mut lines = String::new();
    if asked.has("--performance") {
        let measured = performance::snapshot(&server()?.measured().filter(performance::is_plain)?);
        lines = performance::lines(&measured);
        shown.insert("performance".into(), measured.into());
    }
    if agent {
        let mut whole = Map::new();
        whole.insert("command".into(), "status".into());
        whole.insert("ok".into(), true.into());
        whole.insert("exit".into(), 0.into());
        whole.extend(shown);
        if !notes.is_empty() {
            whole.insert("errors".into(), notes.as_slice().into());
        }
        return Some((pyjson::dumps_letters(&Value::Object(whole)) + "\n", 0));
    }
    if asked.has("--json") {
        return Some((pyjson::dumps(&Value::Object(shown)) + "\n", 0));
    }
    if shown.contains_key("error") {
        return None;
    }
    let state = shown.get("state")?.as_str()?;
    let model = shown.get("model")?.as_str()?;
    let gone = LINE.no_model.get(model);
    let model = gone.map_or(model, String::as_str);
    let said = match (runs, state) {
        (true, "model loading") => state.to_owned(),
        (true, _) => format!("{state}, model: {model}"),
        (false, _) => format!("not running, model: {model}"),
    };
    let code = u8::from(!runs && gone.is_some());
    Some((format!("{lines}jarvis: {said}, profile: {profile}\n"), code))
}

/// The settings, and what every command says of them.
pub struct Settings {
    pub values: Map<String, Value>,
    pub notes: Vec<String>,
}

/// The settings. `None` when they are wrong: Python says what is.
pub fn settings(place: &Place) -> Option<Settings> {
    let folders = Folders::of_user()?;
    let text = match fs::read_to_string(place.settings_file()) {
        Err(missing) if missing.kind() == ErrorKind::NotFound => String::new(),
        read => read.ok()?,
    };
    let read = parse(&text, &folders).ok()?;
    let notes = read.migration.retired.iter();
    Some(Settings {
        values: read.values,
        notes: notes.map(|note| format!("config: {note}")).collect(),
    })
}

/// Asks the service for its status. `Some(None)` when none runs, `None` when Python has to ask.
fn ask() -> Option<Option<Map<String, Value>>> {
    let Some(mut service) = service() else {
        return Some(None);
    };
    let end = Instant::now() + ANSWER;
    service.set_write_timeout(Some(ANSWER)).ok()?;
    service.write_all(b"{\"command\": \"status\"}\n").ok()?;
    let line = first_line(&mut service, end).ok()?;
    serde_json::from_slice(&line).ok().map(Some)
}

/// What `asked` gives, asked again until it gives something or `most` is over.
pub fn waited<T>(most: Duration, pause: Duration, asked: impl Fn() -> Option<T>) -> Option<T> {
    let until = Instant::now() + most;
    loop {
        let found = asked();
        if found.is_some() || Instant::now() >= until {
            return found;
        }
        thread::sleep(pause);
    }
}

/// The line the service answers. However slowly its parts come, the last one comes before `end`.
pub fn first_line(service: &mut UnixStream, end: Instant) -> io::Result<Vec<u8>> {
    let mut read = Vec::new();
    let mut part = [0; 4096];
    while !read.contains(&b'\n') && read.len() < LONGEST {
        let left = end.checked_duration_since(Instant::now());
        let left = left.ok_or(ErrorKind::TimedOut)?;
        service.set_read_timeout(Some(left.max(Duration::from_millis(1))))?;
        match service.read(&mut part) {
            Err(error) if error.kind() == ErrorKind::Interrupted => {}
            Ok(0) => break,
            more => read.extend_from_slice(&part[..more?]),
        }
    }
    let end = read.iter().position(|&byte| byte == b'\n');
    read.truncate(end.unwrap_or(read.len()));
    Ok(read)
}

/// The running voice service, at its socket. `None` when none runs, or none that has room.
pub fn service() -> Option<UnixStream> {
    reached().ok()
}

/// The running voice service. `WouldBlock` for one that has no room for one more who asks.
pub fn reached() -> io::Result<UnixStream> {
    runtime_socket("control.sock")
}

/// The part of Jarvis behind the socket called `name`.
pub fn runtime_socket(name: &str) -> io::Result<UnixStream> {
    let runtime = env::var_os("XDG_RUNTIME_DIR").map(PathBuf::from);
    let runtime = runtime
        .filter(|folder| folder.is_absolute())
        .unwrap_or_else(|| {
            PathBuf::from(format!("/run/user/{}", rustix::process::getuid().as_raw()))
        });
    connect(&runtime.join("jarvis-host").join(name))
}

/// Opens the service's socket without a wait, which has no end when too many wait there already.
fn connect(path: &Path) -> io::Result<UnixStream> {
    let flags = SocketFlags::NONBLOCK | SocketFlags::CLOEXEC;
    let socket = socket_with(AddressFamily::UNIX, SocketType::STREAM, flags, None)?;
    net::connect(&socket, &SocketAddrUnix::new(path)?)?;
    let service = UnixStream::from(socket);
    service.set_nonblocking(false)?;
    Ok(service)
}
