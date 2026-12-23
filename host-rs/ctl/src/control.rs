//! `jarvisctl pause`, `resume` and `hush`: one word to the running voice service. And `unload`: one
//! request to the model server.
//!
//! They act, so the word goes out once at most.

use std::{
    io::{self, ErrorKind, Write as _},
    os::unix::net::UnixStream,
    process::ExitCode,
    time::{Duration, Instant},
};

use jarvis_services::{Place, holds, text_of};
use serde_json::{Map, Value};

use crate::{
    agent,
    door::Answer,
    line::{LINE, filled},
    server::Server,
    status::{self, Settings},
};

/// How long the service may take for its whole answer. `control.py` waits as long for each part.
const WAIT: Duration = Duration::from_secs(10);

/// Sends the command when the answer is asked for, which no one does twice.
pub fn answer(command: &str, agent: bool) -> Answer {
    let command = command.to_owned();
    Answer::Goes(Box::new(move || {
        let (text, code) = status::service().map_or_else(
            || (said("not_running").into(), 1),
            |service| match asked(service, &command, WAIT) {
                Ok(line) => told(&command, &line),
                Err(_) => (said("no_answer").into(), 1),
            },
        );
        let text = filled(said("line"), &[("said", &text)]);
        print(&command, &text, &[], code, agent)
    }))
}

/// Asks the model server of this computer to free the model, when the answer is asked for.
pub fn unload(agent: bool, settings: &Settings, place: &Place) -> Answer {
    let Settings { values, notes } = settings;
    let is_remote = values["strata"]["mode"] == "remote";
    let server = Server::usual(values, place);
    let notes = notes.clone();
    Answer::Goes(Box::new(move || {
        let freed = !is_remote && server.unload();
        let text = &LINE.unload[match freed {
            true => "done",
            false if is_remote => "remote",
            false => "failed",
        }];
        print("unload", text, &notes, u8::from(!freed), agent)
    }))
}

/// Says what came of a command. An agent also gets the notes, which people read before it.
fn print(command: &str, text: &str, notes: &[String], code: u8, agent: bool) -> ExitCode {
    let shown = match agent {
        true => agent::lines(command, text, notes, code),
        false => format!("{text}\n"),
    };
    match io::stdout().write_all(shown.as_bytes()) {
        Ok(()) => ExitCode::from(code),
        Err(_) => ExitCode::FAILURE,
    }
}

/// Sends a word to the running service and returns what it answers, or `None` when none runs. No
/// answer in time, or none that can be read, is one that says so. So is no room for one more who
/// asks: that service runs, and was not told.
pub fn send(command: &str, wait: Duration) -> Option<Map<String, Value>> {
    match status::reached() {
        Ok(service) => Some(heard(asked(service, command, wait))),
        Err(full) if full.kind() == ErrorKind::WouldBlock => Some(heard(Err(full))),
        Err(_) => None,
    }
}

/// What the service says of itself, or `None` when none runs that has room for one more who asks.
pub fn state() -> Option<Map<String, Value>> {
    let service = status::service()?;
    Some(heard(asked(service, "status", WAIT)))
}

/// An answer, or one that says why there is none.
fn heard(line: io::Result<Vec<u8>>) -> Map<String, Value> {
    let read = line.map(|line| serde_json::from_slice::<Value>(&line).ok());
    let why = match read {
        Ok(Some(Value::Object(answer))) => return answer,
        Ok(Some(_)) => return Map::new(),
        Ok(None) => "unreadable",
        Err(_) => "no_answer",
    };
    Map::from_iter([
        ("ok".to_owned(), false.into()),
        ("error".to_owned(), said(why).into()),
    ])
}

/// The line the service answers.
fn asked(mut service: UnixStream, command: &str, wait: Duration) -> io::Result<Vec<u8>> {
    let end = Instant::now() + wait;
    service.set_write_timeout(Some(wait))?;
    // One with no room hangs up after its refusal, maybe before this line is written.
    match service.write_all(format!("{{\"command\": \"{command}\"}}\n").as_bytes()) {
        Err(gone) if gone.kind() == ErrorKind::BrokenPipe => {}
        written => written?,
    }
    status::first_line(&mut service, end)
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

#[cfg(test)]
mod tests {
    #![expect(clippy::unwrap_used, reason = "a test stops at what is wrong")]

    use std::thread;

    use super::*;

    #[test]
    fn a_service_that_answers_bit_by_bit_has_one_wait_for_all_of_it() {
        let (here, mut service) = UnixStream::pair().unwrap();
        let slow = thread::spawn(move || {
            // Each part comes well within the wait. All of them take five times as long.
            for part in *b"{\"ok\": 1}" {
                thread::sleep(Duration::from_millis(100));
                if service.write_all(&[part]).is_err() {
                    break;
                }
            }
        });
        let began = Instant::now();

        assert!(asked(here, "pause", Duration::from_millis(200)).is_err());
        assert!(began.elapsed() < Duration::from_millis(700));
        slow.join().unwrap();
    }

    #[test]
    fn a_service_that_hung_up_before_it_was_asked_is_still_heard() {
        let (here, mut service) = UnixStream::pair().unwrap();
        service.write_all(b"{\"ok\": false}\n").unwrap();
        drop(service);

        let line = asked(here, "pause", WAIT);

        assert_eq!(line.unwrap(), b"{\"ok\": false}");
    }
}
