//! Compares what this library finds on a PC with what Python does, for each case on standard input, one
//! JSON object a line. It says which differ.

use std::{
    io::{self, BufRead as _},
    path::Path,
    process::ExitCode,
};

use jarvis_operations::{There, pc};
use jarvis_services::Place;
use jarvis_settings::folders::Folders;
use jarvis_tools_pc::boundary::Boundary;
use serde::Deserialize;
use serde_json::{Map, Value};

#[derive(Deserialize)]
struct Case {
    /// The user's folders: home, settings, state and data.
    folders: [String; 4],
    sandbox: bool,
    settings: Map<String, Value>,
    boundary: Option<Boundary>,
    there: Option<There>,
}

fn main() -> io::Result<ExitCode> {
    let mut differ = 0;
    for (at, line) in io::stdin().lock().lines().enumerate() {
        let case: Case = serde_json::from_str(&line?)?;
        let [home, config, state, data] = case.folders.map(Into::into);
        let folders = Folders {
            home,
            config,
            state,
            data,
        };
        let place = Place::new(&folders, case.sandbox, Path::new("/none/bin/python"));
        let place = place.expect("folders that are text");
        let boundary = pc::boundary(&case.settings, &place, false);
        let there = boundary.as_ref();
        let there = there.and_then(|boundary| There::of_pc(&case.settings, &place, boundary));
        let ours = [format!("{boundary:?}"), format!("{there:?}")];
        let theirs = [format!("{:?}", case.boundary), format!("{:?}", case.there)];
        for (ours, theirs) in ours.iter().zip(&theirs) {
            if ours != theirs {
                differ += 1;
                println!("{at}\n  here   {ours}\n  Python {theirs}");
            }
        }
    }
    println!("{differ} differ");
    Ok(ExitCode::from(u8::from(differ > 0)))
}
