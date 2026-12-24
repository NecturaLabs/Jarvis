//! A conversation is read, fitted, summed up and saved as Python does it. `JARVIS_CONVERSATIONS` names a file
//! with other cases (`tests/conversation_cases.py`).

use std::{fs, os::unix::fs::PermissionsExt as _, path::Path};

use jarvis_agent::conversation::{Conversation, whole};
use serde_json::{Value, json};

const CASES: &str = concat!(
    env!("CARGO_MANIFEST_DIR"),
    "/../../contracts/cases/conversation.json"
);

fn held(memory: &Conversation) -> Value {
    json!({
        "cost": memory.cost(),
        "marks": [
            memory.is_summary_outside, memory.is_summary_private,
            memory.holds_outside_but(&["process"]), memory.holds_private(),
        ],
        "messages": memory.messages(),
    })
}

/// 1 and 1.0 are the same number to whoever reads the file.
fn plain(value: &Value) -> Value {
    match value {
        Value::Number(number) => number.as_f64().into(),
        Value::Array(values) => values.iter().map(plain).collect(),
        Value::Object(fields) => {
            let fields = fields
                .iter()
                .map(|(name, value)| (name.clone(), plain(value)));
            Value::Object(fields.collect())
        }
        other => other.clone(),
    }
}

fn saved(memory: &Conversation, folder: &Path) -> Value {
    let file = folder.join("saved.json");
    memory.save(&file).unwrap();
    assert_eq!(
        fs::metadata(&file).unwrap().permissions().mode() & 0o777,
        0o600
    );
    let mut again = Conversation::default();
    again.load(&file);
    assert_eq!(again.messages(), memory.messages());
    let mut saved: Value = serde_json::from_str(&fs::read_to_string(&file).unwrap()).unwrap();
    assert!(saved["saved_at"].as_f64().unwrap() > 1.7e9);
    saved["saved_at"] = 0.0.into();
    saved
}

#[test]
fn a_conversation_is_kept_as_in_python() {
    let cases = std::env::var("JARVIS_CONVERSATIONS").unwrap_or(CASES.into());
    let cases: Vec<Value> = serde_json::from_str(&fs::read_to_string(cases).unwrap()).unwrap();
    assert!(!cases.is_empty());
    for case in cases {
        let folder = tempfile::tempdir().unwrap();
        let file = folder.path().join("one.json");
        fs::write(&file, case["file"].to_string()).unwrap();
        fs::set_permissions(&file, fs::Permissions::from_mode(0o600)).unwrap();
        let read = || {
            let mut memory = Conversation::new(case["budget"].as_u64().unwrap());
            let is_read = memory.load(&file);
            (memory, is_read)
        };
        let same = |name: &str, ours: Value| {
            assert_eq!(plain(&ours), plain(&case["then"][name]), "{name} of {case}");
        };
        let (mut memory, is_read) = read();
        same("is_read", is_read.into());
        same("read", held(&memory));
        same("over", memory.is_over().into());
        same("saved", saved(&memory, folder.path()));
        let file = case["file"].as_object().unwrap();
        let voices = Conversation::of_the_voice(file, memory.budget);
        same("voice", held(&voices));
        let count = memory.to_fold();
        same("to_fold", count.into());
        memory.fold(count, " A summary. ");
        same("folded", held(&memory));
        let (mut memory, _) = read();
        same(
            "shed",
            json!([memory.shed_work(memory.shed_to()), held(&memory)]),
        );
        let (mut memory, _) = read();
        let dropped = memory.drop_to_fit(case["spare"] == true);
        same("dropped", json!([dropped, held(&memory)]));
    }
}

#[test]
fn work_ends_after_the_last_call_whose_results_all_came_back() {
    let call = |ids: &[&str]| {
        let calls = ids
            .iter()
            .map(|id| json!({"id": id, "function": {"name": "search"}}));
        json!({"role": "assistant", "content": "", "tool_calls": calls.collect::<Vec<_>>()})
    };
    let result = |id: &str| json!({"role": "tool", "tool_call_id": id, "content": "found"});
    assert_eq!(whole(&[call(&["c1"]), result("c1"), call(&["c2"])]), 2);
    assert_eq!(whole(&[call(&["c1", "c2"]), result("c1")]), 0);
    assert_eq!(whole(&[call(&["c1", "c2"]), result("c1"), result("c2")]), 3);
    assert_eq!(whole(&[call(&["c1"]), result("c1"), result("other")]), 2);
}
