//! The cases in `contracts/cases/own-updates.json`, recorded from Python's `update.py`: what an
//! update of Jarvis runs, says and writes down, and which services run and which files are there
//! afterwards.
//!
//! `tests/own_update_cases.py` puts a case to Python. The programs run for real in both: Git with
//! a checkout, and scripts in the place of systemd, `uv` and the updated Jarvis.

mod held;
mod laid_out;
mod updating;

use std::thread;

use serde_json::Value;
use updating::{go, lay_out};

#[test]
fn an_update_does_what_python_does() {
    let cases: Value =
        serde_json::from_str(include_str!("../../../contracts/cases/own-updates.json")).unwrap();
    let all = cases["cases"].as_array().unwrap();
    let put = |case: &Value| {
        let home = tempfile::tempdir().unwrap();
        let home = home.path().to_str().unwrap();
        lay_out(home, case, &cases["runs"]);
        let got = go(home, case);
        let asked = case["does"].as_object().unwrap().iter();
        let wrong = asked.filter(|(what, asked)| got[what] != **asked);
        let wrong = wrong.map(|(what, asked)| {
            let (about, got) = (&case["about"], &got[what]);
            format!("{about}: {what}\n{got}\nnot\n{asked}")
        });
        wrong.collect::<Vec<_>>()
    };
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
