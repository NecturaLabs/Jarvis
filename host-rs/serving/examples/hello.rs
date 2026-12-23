//! Prints what `jarvis-web serve` knows of a site before its first request, for the comparison with
//! Python (`tests/test_webchat_serve.py`). It is no command of a program: the answer holds secrets.

use std::{env, path::Path, process::ExitCode};

use jarvis_serving::options::Options;

fn main() -> ExitCode {
    let mut words = env::args().skip(1);
    let python = words.next().unwrap_or_default();
    let words: Vec<String> = words.collect();
    let told = Options::read(&words)
        .and_then(|options| jarvis_serving::read(&options, Path::new(&python)));
    match told {
        Ok(read) => {
            println!("{}", read.hello);
            ExitCode::SUCCESS
        }
        Err(stop) => {
            eprintln!("{}", stop.said);
            ExitCode::from(stop.code)
        }
    }
}
