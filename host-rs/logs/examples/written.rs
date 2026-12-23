//! Writes log files as a test says, for a comparison with Python (`tests/test_log_program.py`).
//!
//! `written <state folder> <program> <settings>`: the settings are TOML. Each line of the input is one
//! thing to do, and is answered with a line once it is done.

use std::{
    error::Error,
    io::{self, BufRead as _},
    path::{Path, PathBuf},
    thread,
    time::Instant,
};

use jarvis_log::{Event, Level, Outcome, Place};
use jarvis_logs::{Labels, LogFiles};
use jarvis_settings::folders::Folders;
use serde_json::Value;

fn labels(said: &Value) -> Labels {
    let label = |name: &str| said[name].as_str().unwrap_or_default().to_owned();
    Labels {
        request: label("request"),
        session: label("session"),
        account: label("account"),
        channel: label("channel"),
        source: label("source"),
    }
}

fn event(number: u64, pad: &str) {
    Event::new(Level::Info, "tool.call.ended", "A tool call ended")
        .request("0123abcd")
        .outcome(Outcome::Ok)
        .count("calls", number)
        .code("what", pad)
        .write();
}

/// Writes events from several threads at once. Returns how long it took in nanoseconds.
fn many(place: &Place, threads: u64, count: u64, pad: &str) -> u128 {
    let began = Instant::now();
    thread::scope(|scope| {
        for number in 0..threads {
            scope.spawn(move || {
                jarvis_log::write_to(Some(place.clone()));
                (0..count).for_each(|at| event(number * count + at, pad));
            });
        }
    });
    began.elapsed().as_nanos()
}

fn main() -> Result<(), Box<dyn Error>> {
    let args: Vec<_> = std::env::args().skip(1).collect();
    let [state, process, settings] = args.as_slice() else {
        return Err("written <state folder> <program> <settings>".into());
    };
    let home = PathBuf::from("/nonexistent");
    let folders = Folders {
        home: home.clone(),
        config: home.clone(),
        state: home.clone(),
        data: home,
    };
    let settings = jarvis_settings::parse(settings, &folders).ok();
    let files = LogFiles::open(Path::new(state), process, settings.as_ref());
    for line in io::stdin().lock().lines() {
        let said: Value = serde_json::from_str(&line?)?;
        let place = files.place(labels(&said["labels"]));
        let number = |name: &str| said[name].as_u64().unwrap_or(1);
        let mut answer = 0;
        match said["do"].as_str() {
            Some("line") => place(said["line"].as_str().unwrap_or_default()),
            Some("events") => {
                let pad = said["pad"].as_str().unwrap_or("x");
                answer = many(&place, number("threads"), number("count"), pad);
            }
            Some("move") => {
                if let Some(mover) = files.move_model_log() {
                    mover.join().map_err(|_| "the mover failed")?;
                    answer = 1;
                }
            }
            _ => return Err("nothing to do".into()),
        }
        println!("{answer}");
    }
    Ok(())
}
