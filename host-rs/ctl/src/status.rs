//! `jarvisctl status`: what the voice service says of itself on its control socket, or the state of
//! the model when it does not run.

use std::{
    io::{self, ErrorKind, Read as _},
    os::unix::net::UnixStream,
    thread,
    time::{Duration, Instant},
};

use jarvis_program::pyjson;
use jarvis_services::{
    Mode, Place, Role, Strata, holds, profiles,
    systemd::Systemd,
    text_of,
    units::{JARVIS, STRATA},
};
use jarvis_system::service;
use serde_json::{Map, Value};

use crate::{
    control,
    door::{Done, Undone},
    line::{Asked, LINE},
    performance,
    server::{self, Server},
};

type Values = Map<String, Value>;

/// More than any answer.
const LONGEST: usize = 1 << 20;

/// The answer and the exit code.
pub fn answer(asked: &Asked, agent: bool, settings: &Settings, place: &Place) -> (String, u8) {
    let is_local = settings.values["strata"]["mode"] == "local";
    let (mut shown, said, code) = match is_local {
        true => local(&settings.values, place),
        false => split(&settings.values, place),
    };
    let mut lines = String::new();
    if is_local && asked.has("--performance") {
        let measured = Server::usual(&settings.values, place).measured();
        let measured = performance::snapshot(&measured);
        lines = performance::lines(&measured);
        shown.insert("performance".into(), measured.into());
    }
    if agent {
        let mut whole = Map::new();
        whole.insert("command".into(), "status".into());
        whole.insert("ok".into(), true.into());
        whole.insert("exit".into(), 0.into());
        whole.extend(shown);
        if !settings.notes.is_empty() {
            whole.insert("errors".into(), settings.notes.as_slice().into());
        }
        return (pyjson::dumps_letters(&Value::Object(whole)) + "\n", 0);
    }
    if asked.has("--json") {
        return (pyjson::dumps(&Value::Object(shown)) + "\n", 0);
    }
    (format!("{lines}{said}\n"), code)
}

/// What a Jarvis says of itself whose model server is on another computer, or that is one for others.
/// Also the line and the exit code for people.
pub fn split(values: &Values, place: &Place) -> (Values, String, u8) {
    let strata = Strata::of(values, Mode::Normal);
    let is_remote = strata.mode == Role::Remote;
    let reply = is_remote.then(control::state).flatten();
    let reply = reply.filter(|reply| !reply.is_empty());
    let state = reply.as_ref().and_then(|reply| reply.get("state"));
    let state = state.map_or_else(|| "unavailable".into(), text_of);
    let paused = reply.as_ref().and_then(|reply| reply.get("paused"));
    let paused = paused.is_some_and(holds);
    let knows = reply.filter(|reply| {
        let is_well = reply.get("ok").is_some_and(holds);
        is_well && reply.contains_key("model_reachable")
    });
    let mut shown = match knows {
        Some(mut reply) => {
            reply.shift_remove("ok");
            reply
        }
        None => {
            let looked = Server::of(values, &strata, place).look();
            let mut shown = looked.fields();
            shown.insert("state".into(), state.into());
            shown.insert("paused".into(), paused.into());
            shown
        }
    };
    let unit = if is_remote { JARVIS } else { STRATA };
    let runs = matches!(&*Systemd { place }.state(unit), "active" | "activating");
    shown.insert("running".into(), runs.into());
    profiled(&mut shown, place);
    let label = &LINE.server[if is_remote { "remote" } else { "backend" }];
    let mut said = server::shown(label, &shown);
    if is_remote {
        let state = shown.get("state").filter(|_| runs);
        let state = state.map_or_else(|| "not running".into(), text_of);
        said = format!("jarvis: {state}, {said}");
    }
    let is_there = shown.get("model_reachable").is_some_and(holds);
    (shown, said, u8::from(!is_there))
}

/// The same of a Jarvis with a model server of its own.
fn local(values: &Values, place: &Place) -> (Values, String, u8) {
    let mut reply = control::state();
    let is_well = |reply: &mut Values| reply.shift_remove("ok").is_some_and(|ok| holds(&ok));
    let runs = reply.is_some();
    let mut shown = match reply.take_if(is_well) {
        Some(shown) => shown,
        None => {
            let server = Server::usual(values, place);
            let model = server.state().unwrap_or_else(|| server.gone().into());
            let mut shown = Map::new();
            shown.insert("state".into(), "unavailable".into());
            shown.insert("paused".into(), false.into());
            shown.insert("model".into(), model.into());
            if let Some(reply) = reply {
                let why = reply.get("error").map(text_of);
                let why = why.unwrap_or_else(|| "no answer".into());
                shown.insert("error".into(), why.into());
            }
            shown
        }
    };
    shown.insert("running".into(), runs.into());
    let profile = profiled(&mut shown, place);
    let field = |name: &str| shown.get(name).map_or_else(|| "None".into(), text_of);
    let model = field("model");
    let gone = LINE.no_model.get(&model);
    let (said, code) = match (shown.get("error"), runs) {
        (Some(why), _) => {
            let why = text_of(why);
            (
                format!("running but not answering ({why}), model: {model}"),
                1,
            )
        }
        (None, true) => {
            let state = field("state");
            let model = gone.unwrap_or(&model);
            match &*state {
                "model loading" => (state, 0),
                _ => (format!("{state}, model: {model}"), 0),
            }
        }
        (None, false) => (
            format!("not running, model: {}", gone.unwrap_or(&model)),
            u8::from(gone.is_some()),
        ),
    };
    let said = format!("jarvis: {said}, profile: {profile}");
    (shown, said, code)
}

/// Adds the profile of the service, or the one the user chose, and which one it is moving to.
fn profiled(shown: &mut Values, place: &Place) -> String {
    // A service in the other profile is being moved.
    let chosen = profiles::name(place);
    let profile = shown.get("profile").and_then(Value::as_str);
    let profile = profile.unwrap_or(chosen).to_owned();
    shown.insert("profile".into(), profile.clone().into());
    if profile != chosen {
        shown.insert("switching_to".into(), chosen.into());
    }
    profile
}

/// The settings, and what every command says of them.
pub struct Settings {
    pub values: Map<String, Value>,
    pub notes: Vec<String>,
}

impl Settings {
    /// Of a command that does not read them.
    pub fn none() -> Self {
        Self {
            values: Map::new(),
            notes: Vec::new(),
        }
    }
}

/// The settings, as they are read by every command that needs them.
pub fn settings(place: &Place) -> Done<Settings> {
    read_settings(place).map_err(|why| Undone::wrong(&why))
}

/// The settings, or why they are refused.
pub fn read_settings(place: &Place) -> Result<Settings, String> {
    let read = place.settings().map_err(|why| why.0)?;
    let notes = read.migration.retired.iter();
    Ok(Settings {
        values: read.values,
        notes: notes.map(|note| format!("config: {note}")).collect(),
    })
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
    service::connect(&service::socket("control.sock"))
}
