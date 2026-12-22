//! What is judged of commands, from the cases Python is held to as well
//! (`contracts/cases/serious.json`, `tests/test_pc_cases.py`).

#![expect(clippy::unwrap_used, reason = "a test stops at what is wrong")]

use std::{collections::BTreeMap, fs, path::Path};

use jarvis_tools_pc::serious::serious_command;
use serde::Deserialize;

fn cases<T: for<'a> Deserialize<'a>>(name: &str) -> T {
    let folder = Path::new(env!("CARGO_MANIFEST_DIR")).join("../../contracts/cases");
    serde_json::from_slice(&fs::read(folder.join(name)).unwrap()).unwrap()
}

#[derive(Deserialize)]
struct Commands {
    commands: BTreeMap<String, String>,
}

#[test]
fn commands_are_judged_as_the_cases_say() {
    let cases: Commands = cases("serious.json");
    let read = cases.commands.keys().map(|command| {
        let why = serious_command(command).unwrap_or_default();
        (command.clone(), why.to_owned())
    });
    assert_eq!(read.collect::<BTreeMap<_, _>>(), cases.commands);
}
