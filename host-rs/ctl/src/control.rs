//! `jarvisctl pause`, `resume` and `hush`: one word to the running voice service. And `unload`: one
//! request to the model server.
//!
//! They act, so the word goes out once at most: from then on nothing is left to Python, which would
//! say it again.

use std::{
    io::{self, ErrorKind, Read as _, Write as _},
    os::unix::net::UnixStream,
    path::Path,
    process::ExitCode,
    time::Duration,
};

use jarvis_services::{Mode, Place, Strata, holds, text_of};
use jarvis_settings::folders::Folders;
use serde_json::{Map, Value};

use crate::{
    agent,
    door::Answer,
    line::{LINE, filled},
    status,
    strata::Server,
};

/// How long the service may take for each part of its answer, as in `control.py`.
const WAIT: Duration = Duration::from_secs(10);
/// More than any answer.
const LONGEST: usize = 1 << 20;

/// Sends the command when the answer is asked for, which no one does twice.
pub fn answer(command: &str, agent: bool) -> Answer {
    let command = command.to_owned();
    Answer::Goes(Box::new(move || {
        let (text, code) = status::service().map_or_else(
            || (said("not_running").into(), 1),
            |service| match asked(service, &command) {
                Ok(line) => told(&command, &line),
                Err(_) => (said("no_answer").into(), 1),
            },
        );
        let text = filled(said("line"), &[("said", &text)]);
        print(&command, &text, code, agent)
    }))
}

/// Asks the model server of this computer to free the model, when the answer is asked for. `None`
/// for Python.
pub fn unload(agent: bool, python: &Path) -> Option<Answer> {
    let settings = status::settings()?;
    if settings["strata"]["mode"] != "local" {
        return None;
    }
    let strata = Strata::of(&settings, Mode::Normal);
    let place = Place::new(&Folders::of_user()?, false, python)?;
    let server = Server::of(&settings, &strata, &place)?;
    Some(Answer::Goes(Box::new(move || {
        let freed = server.unload();
        let text = &LINE.unload[if freed { "done" } else { "failed" }];
        print("unload", text, u8::from(!freed), agent)
    })))
}

/// Says what came of a command.
fn print(command: &str, text: &str, code: u8, agent: bool) -> ExitCode {
    let shown = match agent {
        true => agent::lines(command, text, code),
        false => format!("{text}\n"),
    };
    match io::stdout().write_all(shown.as_bytes()) {
        Ok(()) => ExitCode::from(code),
        Err(_) => ExitCode::FAILURE,
    }
}

/// The line the service answers.
fn asked(mut service: UnixStream, command: &str) -> io::Result<Vec<u8>> {
    service.set_write_timeout(Some(WAIT))?;
    service.set_read_timeout(Some(WAIT))?;
    // One with no room hangs up after its refusal, maybe before this line is written.
    match service.write_all(format!("{{\"command\": \"{command}\"}}\n").as_bytes()) {
        Err(gone) if gone.kind() == ErrorKind::BrokenPipe => {}
        written => written?,
    }
    let mut read = Vec::new();
    let mut part = [0; 4096];
    while !read.contains(&b'\n') && read.len() < LONGEST {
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

/// What an answer says, and the exit code.
fn told(command: &str, line: &[u8]) -> (String, u8) {
    let Ok(answer) = serde_json::from_slice::<Value>(line) else {
        return (said("unreadable").into(), 1);
    };
    let nothing = Map::new();
    let answer = answer.as_object().unwrap_or(&nothing);
    let is = |name: &str| answer.get(name).is_some_and(holds);
    if !is("ok") {
        let error = answer.get("error").map(text_of);
        return (error.unwrap_or_else(|| said("failed").into()), 1);
    }
    let same = !is("changed") && command != "hush";
    let name = if same {
        format!("{command}_same")
    } else {
        command.to_owned()
    };
    (said(&name).into(), 0)
}

fn said(name: &str) -> &'static str {
    &LINE.control[name]
}
