//! The cases in `contracts/cases/own-updates.json`, recorded from the Python it was
//! first written in: what an update of Jarvis runs, says and writes down, and which services run and which files are there
//! afterwards.
//!
//! `tests/own_update_cases.py` puts a case to the command. The programs run for real in both: Git
//! with a checkout, and scripts in the place of systemd, `uv` and the updated Jarvis.

mod compared;
mod held;
mod laid_out;
mod updating;

use std::thread;

use compared::wrong;
use serde_json::Value;

#[test]
fn an_update_does_what_python_does() {
    let cases: Value =
        serde_json::from_str(include_str!("../../../contracts/cases/own-updates.json")).unwrap();
    let all = cases["cases"].as_array().unwrap();
    let put = |case: &Value| wrong(case, &cases["runs"]);
    let wrong: Vec<_> = thread::scope(|scope| {
        let parts: Vec<_> = all
            .chunks(all.len().div_ceil(4))
            .map(|part| scope.spawn(move || part.iter().flat_map(put).collect::<Vec<_>>()))
            .collect();
        let parts = parts.into_iter();
        parts.flat_map(|part| part.join().unwrap()).collect()
    });
    assert!(wrong.is_empty(), "{}", wrong.join("\n\n"));
}
