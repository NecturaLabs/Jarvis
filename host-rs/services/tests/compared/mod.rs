//! Holds what an update does to what a case has.

use serde_json::Value;

use crate::updating::{go, lay_out};

/// What an update does differently than the case has it.
pub fn wrong(case: &Value, runs: &Value) -> Vec<String> {
    let home = tempfile::tempdir().unwrap();
    let home = home.path().to_str().unwrap();
    lay_out(home, case, runs);
    let got = go(home, case);
    let asked = case["does"].as_object().unwrap().iter();
    let wrong = asked.filter(|(what, asked)| got[what] != **asked);
    let wrong = wrong.map(|(what, asked)| {
        let (about, got) = (&case["about"], &got[what]);
        format!("{about}: {what}\n{got}\nnot\n{asked}")
    });
    wrong.collect()
}
